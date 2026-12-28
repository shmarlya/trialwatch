"""The evidence check (ADR-004): judge one trial against a requirement set, using every current
document linked to it: retrieve → extract → verify → judge, logging every step.

1. Questions come from the requirement set (checks/requirement_sets/*.json) and the trial's
   registered information, whatever source gave it: e.g. one question per registered primary
   endpoint. The model does not decide what to look for.
2. Retrieve (checks/retrieval.py): full-text search over the page text of the trial's documents (of
   the kinds the set reads) picks the pages each question needs; small documents are sent whole.
3. Extract: one model call per trial returns, per question, whether it found evidence, a verbatim
   quote, its document and page, and what kind of evidence it is. The model does not judge.
   Questions it could not settle from retrieved pages are asked again with every page, so a
   retrieval miss can never turn into "not reported". Documents too long for one request are read
   part by part (checks/parts.py), and so are those the set reads last, for what the others lack.
4. Verify (checks/verify.py): code checks that each quote really occurs on the cited page.
   What the rules would leave undecided is asked once more with the PDF pages themselves
   (checks/second_try.py), and those answers are verified the same way.
5. Judge: the set's rules (checks/requirements.py) turn verified evidence into parts and a label.
   Anything they can't settle is undecided, never a guess.

A trial of which nothing can be read (every results file broken, or the model refuses it) is judged too:
all its items count as not reported, with the reason (`unread`, ADR-012).

Each judgement records its inputs at that moment (the trial record and document versions read); each
run records the prompt and requirement set it used. On the autonomy ladder (card 02) this is rung 3,
a fixed workflow with one LLM step inside. A run adds rows; nothing is updated.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal

import psycopg
from opentelemetry.trace import StatusCode

from trialwatch import batching, config, fingerprint, llm, telemetry
from trialwatch.checks import requirements
from trialwatch.checks import trace as tracing
from trialwatch.checks.ask import (MAX_FILES_BYTES, OPERATION, ask, build_files_request, build_request,
                                   expected_output_tokens, found_value, is_pdf, no_clear_answer, question_keys,
                                   request_for_trace, why_no_answer)
from trialwatch.checks.parts import PartsRead, Place, best_places, next_part, place_of, places_of
from trialwatch.checks.prompts import Prompt, load_prompt
from trialwatch.checks.requirements import Question, RequirementSet
from trialwatch.checks.retrieval import pages_to_send_first, search, search_query_for
from trialwatch.checks.second_try import (PagesSent, answer_with_registered_page, page_read_by_ocr, pages_to_send,
                                          pages_to_show)
from trialwatch.checks.settings import Settings
from trialwatch.checks.verify import (has_readable_text, numbers_in_order, numbers_tied_to_item, read_enough,
                                      some_page_readable, text_around, verify, why_not_verified)
from trialwatch.db import batches as batches_db
from trialwatch.db import checks as checks_db
from trialwatch.db import core
from trialwatch.db.core import Page
from trialwatch.llm import CallResult, MessagesClient
from trialwatch.progress import Progress, report
from trialwatch.progress import count as count_done
from trialwatch.trials import ocr, readiness

# A trial's calls by number: 1 the first questions, 2 widening, 3 the second try with the PDF pages, and this one,
# the first questions once more when their answer was cut off. The parts of long documents follow, from 5 on
LONGER_CALL = 4
# Ends the error of a trial that can't be read now but was, from the same documents: that judgement stays
EARLIER_STAYS = "; its earlier result stays"


def trial_pages(conn: psycopg.Connection, trial_id: int, requirement_set: RequirementSet) -> list[Page]:
    """Every page of the current version of each document of the set's kinds linked to the trial."""
    return core.trial_pages(conn, trial_id, requirement_set.document_kinds)


# --- extraction ------------------------------------------------------------------------------


def _milliseconds_since(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# --- rules -----------------------------------------------------------------------------------

@dataclass(frozen=True)
class Evidence:
    key: str
    # True: found; False: not found; None: the model said it doesn't know
    found: bool | None
    kind: str | None
    quote: str
    page: Page | None
    note: str
    verified: bool
    # the model saw every page of the documents when it gave this answer, and every page had
    # readable text (a scanned page without a text layer counts as not seen)
    whole: bool
    # the page the model cited, when the quote was found on a page near it instead (`page`)
    cited_page_no: int | None = None
    # why the quote of a found answer was not accepted (checks/verify.py), when it was not
    rejected: str | None = None
    # the page's text around a verified quote (checks/verify.py text_around), which says what a number counts
    around: str = ""
    # the page's text lacks the quote; the model and OCR both read it from the page's picture (second try)
    from_picture: bool = False
    # the kind of the document it was found in, when only the documents read last have it
    only_in: str | None = None


@dataclass
class TrialResult:
    label: str | None = None
    error: str | None = None
    # why nothing of it could be read, for the public: every item counts as not reported (ADR-012)
    unread: str | None = None
    widened: int = 0
    evidence: int = 0
    verified: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    # the model calls made for this trial: (number, see LONGER_CALL; the call; its request as sent, for
    # core.llm_call)
    calls: list[tuple[int, CallResult, dict]] = field(default_factory=list)
    served_by: list[str] = field(default_factory=list)
    # the inputs read at this moment: the trial record and the document versions
    record_id: int | None = None
    document_versions: list[int] = field(default_factory=list)
    # the run whose judgement this check confirmed (the same outcome, no new model call), or None
    confirmed: int | None = None


def count_call(result: TrialResult, number: int, call: CallResult, sent: dict) -> None:
    """Add a model call (and `sent`, its request as recorded) to the trial's, with its tokens and the
    model that answered."""
    result.input_tokens += call.input_tokens
    result.output_tokens += call.output_tokens
    result.cache_write_tokens += call.cache_write_tokens
    result.cache_read_tokens += call.cache_read_tokens
    result.calls.append((number, call, sent))
    if call.served_by:
        result.served_by.append(call.served_by)


def trial_costs(result: TrialResult) -> list[llm.CallCost]:
    found = []
    for numbered in result.calls:
        call = numbered[1]
        for cost in call.costs:
            found.append(cost)
    return found


def record_calls(conn: psycopg.Connection, run_id: int, trial_id: int, result: TrialResult,
                 trace: "tracing.Trace") -> None:
    """Add the trial's model calls to core.llm_call, made for the session's actor; each call step of the
    trace names its call."""
    for number, call, sent in result.calls:
        call_id = llm.record(conn, call, sent, operation=OPERATION, check_run_id=run_id, trial_id=trial_id,
                             call_number=number)
        for step in trace.steps:
            if step["name"] == "call" and step["data"]["call"] == number:
                step["data"]["llm_call"] = call_id


def questions_to_widen(questions: list[Question], first_answers: dict[str, dict], whole_first: bool,
                       not_reported_kinds: frozenset[str] = frozenset()) -> list[Question]:
    """Questions to ask again with every page (none if all were sent): those not found in the
    retrieved pages or that the model didn't know about there, and endpoints found there only as not
    reported, whose numeric result may sit on a page retrieval missed."""
    retry = []
    if whole_first:
        return retry
    for question in questions:
        answer = first_answers.get(question.key)
        found = None
        kind = None
        if answer is not None:
            found = found_value(answer.get("found"))
            kind = answer.get("kind")
        if found is not True:
            retry.append(question)
        elif question.rule == "numeric_result" and kind in not_reported_kinds:
            retry.append(question)
    return retry


def total_text_length(pages: list[Page]) -> int:
    total = 0
    for page in pages:
        total += len(page.text)
    return total


def text_or_empty(value: str | None) -> str:
    if not value:
        return ""
    return value


# How far from the cited page a quote may be found: the model is shown a page with its neighbours and
# sometimes cites the page next to the one the passage is on (or a passage runs over a page break)
NEARBY_PAGES = 2


# Answers that give a result's data: their numbers prove them, so a word or two may differ from the page
RESULT_KINDS = ("numeric_result", "partial_result")


def page_with_quote(quote: str, document: int | None, cited: int | None, pages_by_ref: dict[tuple, Page]
                    ) -> Page | None:
    """The page the model cited when the quote is on it, or else the nearest page of the same document
    within NEARBY_PAGES that has it."""
    if not isinstance(cited, int):
        return None
    for distance in range(NEARBY_PAGES + 1):
        for page_no in (cited - distance, cited + distance):
            page = pages_by_ref.get((document, page_no))
            if verify(quote, page):
                return page
    return None


def evidence_from_answer(key: str, answer: dict, whole: bool, pages_by_ref: dict[tuple, Page],
                         items: dict[str, str | None] | None = None) -> Evidence:
    """One model answer as Evidence, with its quote checked against the page it cites or one near it (the
    evidence then names that page). Two more ways count on the cited page only (checks/verify.py): a
    result with a few words changed, by its numbers, and a table's short result cell, tied to the
    registered item asked about: `items` has the item of each of the trial's questions, by key."""
    found = found_value(answer.get("found"))
    quote = text_or_empty(answer.get("quote"))
    note = text_or_empty(answer.get("note"))
    kind = answer.get("kind")
    if found is not True:
        return Evidence(key, found, kind, quote, None, note, False, whole)
    document = answer.get("document")
    cited = answer.get("page")
    has_quote = page_with_quote(quote, document, cited, pages_by_ref)
    if has_quote is not None:
        cited_page_no = None
        if has_quote.page_no != cited:
            cited_page_no = cited
        return Evidence(key, found, kind, quote, has_quote, note, True, whole, cited_page_no=cited_page_no,
                        around=text_around(quote, has_quote))
    page = pages_by_ref.get((document, cited))
    if kind in RESULT_KINDS and numbers_in_order(quote, page):
        return Evidence(key, found, kind, quote, page, note, True, whole)
    if items is not None and isinstance(cited, int):
        other_items = [text for other, text in items.items() if other != key and text]
        page_before = pages_by_ref.get((document, cited - 1))
        if numbers_tied_to_item(quote, page, page_before, items.get(key), other_items):
            return Evidence(key, found, kind, quote, page, note, True, whole)
    rejected = why_not_verified(quote, page)
    return Evidence(key, found, kind, quote, page, note, False, whole, rejected=rejected)


@dataclass(frozen=True)
class TrialPreview:
    """What a check of one trial would use now, for a dry run."""

    name: str
    questions: list[Question]
    pages: list[Page]
    # pages with text to quote (a scanned page has none)
    readable: int


def preview(conn: psycopg.Connection, trial_ids: list[int], settings: Settings) -> list[TrialPreview]:
    """The questions and pages a check of each trial would use now, calling nothing."""
    requirement_set = requirements.load(settings.requirements)
    names = core.trial_names(conn, trial_ids)
    previews = []
    for trial_id in trial_ids:
        questions, pages = preview_trial(conn, trial_id, requirement_set)
        readable = len([page for page in pages if has_readable_text(page)])
        previews.append(TrialPreview(names[trial_id], questions, pages, readable))
    return previews


def preview_trial(conn: psycopg.Connection, trial_id: int, requirement_set: RequirementSet
                  ) -> tuple[list[Question], list[Page]]:
    """The questions and pages a check of this trial would use now, without calling anything (dry runs)."""
    record = core.trial_current_record(conn, trial_id)
    pages = trial_pages(conn, trial_id, requirement_set)
    questions = []
    if record is not None:
        questions = requirements.questions_for(requirement_set, record.registered)
    return questions, pages


def trial_context(conn: psycopg.Connection, trial_id: int, record, pages: list[Page]) -> dict:
    """The trial and its documents as the model is told about them, and as the trace records them."""
    name = core.trial_names(conn, [trial_id])[trial_id]
    title = None
    source = None
    if record is not None:
        title = record.registered.get("public_title")
        if not title:
            title = record.registered.get("full_title")
        source = record.source
    documents = []
    seen = set()
    for page in pages:
        if page.doc not in seen:
            seen.add(page.doc)
            document_title = page.title
            if not document_title:
                document_title = "untitled"
            documents.append({"doc": page.doc, "title": document_title, "kind": page.kind})
    return {"name": name, "title": title, "source": source, "documents": documents}


def _ask_with_text(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
                   requirement_set: RequirementSet, questions: list[Question], context: dict, pages: list[Page],
                   readable: bool, result: "TrialResult", trace: "tracing.Trace") -> "Asked | None":
    """The text method: send page text (retrieved pages, or every page of a small document set), then
    ask again with every page what retrieved pages could not settle, part by part when they are too long
    for one request. None on a failed call (result.error says why)."""
    per_question = {}
    if len(pages) <= settings.whole_pages:
        for question in questions:
            per_question[question.key] = pages
        trace.add("retrieval", {"whole": True, "reason": f"{len(pages)} pages, at most {settings.whole_pages}"})
    else:
        searched = []
        for question in questions:
            found = search(conn, pages, search_query_for(question), settings.top_k, settings)
            per_question[question.key] = found.chosen
            searched.append({"key": question.key, "terms": found.terms, "ranked": found.ranked,
                             "chosen": tracing.page_refs(found.chosen)})
        trace.add("retrieval", {"whole": False, "top_k": settings.top_k, "questions": searched})
    first = pages_to_send_first(pages, per_question)
    whole_first = len(first) == len(pages)
    call, call_answers = _ask_with_room(client, settings, prompt, first, questions, context, None, 1, LONGER_CALL,
                                        result, trace)
    if call.error:
        result.error = call.error
        return None
    # each answer is kept with whether the model read the whole document when it gave it
    first_whole = whole_first and readable
    answers = {}
    for key, answer in call_answers.items():
        answers[key] = (answer, first_whole)
    shown = _shown_for(questions, first)

    # widening: questions not settled from retrieved pages are asked again with every page
    # an answer that the result is missing, or only partly there, may be overturned by a page retrieval missed
    retry = questions_to_widen(questions, call_answers, whole_first,
                               requirement_set.not_reported_kinds | requirement_set.left_out_kinds)
    widened_keys = set()
    if not retry:
        return Asked(answers, shown, widened_keys)
    if total_text_length(pages) <= settings.max_text_chars:
        again = _ask_again_with_every_page(client, settings, prompt, retry, context, pages, readable, result, trace)
    else:
        items = {question.key: question.item_text for question in questions}
        again = _ask_in_parts(conn, client, settings, prompt, requirement_set, retry, items, context, pages, readable,
                              {}, result, trace)
    if again.error:
        # recorded, not dropped: judging on the first answers alone would pass a failed call off as a
        # retrieval miss, so the trial is stored as failed and can be run again
        result.error = f"widening: {again.error}"
        return None
    for key, answer in again.answers.items():
        first_answer = answers.get(key, ({}, False))[0]
        if not again.whole and found_value(answer.get("found")) is not True \
                and found_value(first_answer.get("found")) is True:
            # finding nothing in some of the pages never overturns a first answer that found something
            continue
        answers[key] = (answer, again.whole)
        shown[key] = again.shown[key]
        widened_keys.add(key)
    result.widened = len(widened_keys)
    return Asked(answers, shown, widened_keys)


def _ask_with_room(client: MessagesClient, settings: Settings, prompt: Prompt, pages: list[Page],
                   questions: list[Question], context: dict, found: dict[str, str] | None, number: int,
                   longer_number: int, result: "TrialResult", trace: "tracing.Trace") -> tuple[CallResult, dict]:
    """One request, the trial's call `number`. With many questions the answer, its thinking included, can be
    longer than the setup allows: cut off, it is no answer, and they are asked once more with twice the room, as
    call `longer_number`. `found`: what other pages gave, for a part of long documents."""
    request = build_request(settings, prompt, pages, questions, context, found)
    call, answers = ask(client, request, question_keys(questions))
    trace.add("call", tracing.call_data(number, settings, pages, questions), call.duration_ms)
    count_call(result, number, call, request_for_trace(request))
    if call.stop_reason != llm.CUT_OFF:
        return call, answers
    longer = replace(settings, max_tokens=2 * settings.max_tokens)
    longer_request = build_request(longer, prompt, pages, questions, context, found)
    call, answers = ask(client, longer_request, question_keys(questions))
    trace.add("call", tracing.call_data(longer_number, longer, pages, questions), call.duration_ms)
    count_call(result, longer_number, call, request_for_trace(longer_request))
    return call, answers


def _shown_for(questions: list[Question], pages: list[Page]) -> dict[str, list[Page]]:
    """These pages as the ones shown for each of these questions."""
    shown = {}
    for question in questions:
        shown[question.key] = pages
    return shown


def _ask_again_with_every_page(client: MessagesClient, settings: Settings, prompt: Prompt, questions: list[Question],
                               context: dict, pages: list[Page], readable: bool, result: "TrialResult",
                               trace: "tracing.Trace") -> PartsRead:
    """Widening in one request: every page at once."""
    request = build_request(settings, prompt, pages, questions, context)
    call, answers = ask(client, request, question_keys(questions))
    trace.add("call", tracing.call_data(2, settings, pages, questions), call.duration_ms)
    count_call(result, 2, call, request_for_trace(request))
    return PartsRead(answers, _shown_for(questions, pages), whole=readable, error=call.error)


def _ask_in_parts(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
                  requirement_set: RequirementSet, asked: list[Question], items: dict[str, str | None], context: dict,
                  pages: list[Page], readable: bool, known: dict[str, Evidence], result: "TrialResult",
                  trace: "tracing.Trace") -> PartsRead:
    """Read documents part by part (checks/parts.py). Each part is asked the questions still open, with what
    was found for them so far, there or in the documents read before (`known`); a question is open until an
    answer reports what it asks for (a passage saying that there is no result may be followed by the result).
    Keeps the best answer to each. `items` has the registered item of each of the trial's questions, by key."""
    reading = PartsRead()
    pages_by_ref = _pages_by_ref(pages)
    best: dict[str, Evidence] = {}
    best_pages = best_places(conn, pages, asked, settings)
    read: set[Place] = set()
    parts = 0
    still_open = asked
    while still_open:
        part = next_part(pages, read, best_pages, still_open, settings)
        if not part:
            break
        number = _next_call_number(result)
        call, answers = _ask_with_room(client, settings, prompt, part, still_open, context,
                                       _found_so_far(still_open, known, best), number, number + 1, result, trace)
        if call.error:
            reading.error = call.error
            break
        parts += 1
        read.update(places_of(part))
        for question in still_open:
            key = question.key
            reading.shown[key] = reading.shown.get(key, []) + part
            answer = answers.get(key, no_clear_answer(key, "the model gave no answer for a part of the pages"))
            found = evidence_from_answer(key, answer, False, pages_by_ref, items)
            if key not in best or _worth(requirement_set, question, found) > _worth(requirement_set, question, best[key]):
                best[key] = found
                reading.answers[key] = answer
        still_open = _not_reported(requirement_set, still_open, best)
    every_page = places_of(pages)
    reading.whole = readable and read == every_page
    trace.add("parts", {"questions": question_keys(asked), "parts": parts, "pages_read": len(read),
                        "pages": len(every_page), "kinds": _kinds_of(pages, read),
                        "open": question_keys(still_open), "error": reading.error})
    return reading


def _kinds_of(pages: list[Page], read: set[Place]) -> list[str]:
    """The kinds of the documents with a page among those read, sorted."""
    kinds = set()
    for page in pages:
        if place_of(page) in read:
            kinds.add(page.kind)
    return sorted(kinds)


def _next_call_number(result: "TrialResult") -> int:
    """The number of the next part's call: 5, 6 and so on, after the calls with fixed numbers."""
    highest = LONGER_CALL
    for numbered in result.calls:
        highest = max(highest, numbered[0])
    return highest + 1


def _found_so_far(questions: list[Question], known: dict[str, Evidence], best: dict[str, Evidence]) -> dict[str, str]:
    """What other pages gave for these questions, in words for the model, by key: the passages whose quote
    was verified, of the documents read before and of the parts so far. Both are told: each may hold a half
    of the answer."""
    found = {}
    for question in questions:
        passages = []
        for item in (known.get(question.key), best.get(question.key)):
            if item is None or not item.found or not item.verified:
                continue
            words = f'{item.kind}: "{item.quote}" (page {item.page.page_no} of "{item.page.title}"). {item.note}'
            passages.append(" ".join(words.split()))
        if passages:
            found[question.key] = " ".join(passages)
    return found


# How far an answer gets (_worth). One that leaves its question out (e.g. "this stage never started") says more
# than one that finds no result, and less than data: that shows there was something to report
REPORTS_IT = 5
IN_PART = 4
LEAVES_IT_OUT = 3
OTHER_PASSAGE = 2
UNSURE = 1
NOTHING_FOUND = 0


def _worth(requirement_set: RequirementSet, question: Question, item: Evidence) -> int:
    """How far an answer gets, to keep the best of several. What it means that nothing better was found is
    left to the rules."""
    if not _not_reported(requirement_set, [question], {question.key: item}):
        return REPORTS_IT
    if requirements.is_left_out(requirement_set, question, item):
        return LEAVES_IT_OUT
    if item.found is False:
        return NOTHING_FOUND
    if not item.found or not item.verified:
        return UNSURE
    if item.kind == "partial_result":
        return IN_PART
    return OTHER_PASSAGE


def _ask_with_files(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
                    requirement_set: RequirementSet, trial_id: int, questions: list[Question], context: dict,
                    pages: list[Page], result: "TrialResult", trace: "tracing.Trace") -> "Asked | None":
    """The files method: send the file of every document read first whole in one call. The model reads every page of
    every file sent (scanned ones too), so its answers count as the whole document unless a document
    could not be sent. Quotes are still verified against the extracted page text."""
    files = core.trial_files(conn, trial_id, requirement_set.read_first)
    sendable = []
    not_sent = []
    size = 0
    for file in files:
        if is_pdf(file):
            sendable.append(file)
            size += file.size_bytes
        else:
            not_sent.append({"doc": file.doc, "title": file.title, "reason": f"not a PDF ({file.media_type})"})
    documents = []
    for file in sendable:
        documents.append({"doc": file.doc, "title": file.title, "kind": file.kind})
    context = dict(context)
    context["documents"] = documents
    trace.add("retrieval", {"whole": True, "method": "files", "reason": f"whole files sent: {len(sendable)}",
                            "not_sent": not_sent})
    if not sendable:
        result.error = "no PDF file among the documents the requirements read"
        return None
    if size > MAX_FILES_BYTES:
        result.error = f"too large to send in one request: {size / 2**20:.1f} MB of files"
        return None
    # the files sent are the inputs read, whether their page text was extracted or not
    for file in sendable:
        if file.document_version_id not in result.document_versions:
            result.document_versions.append(file.document_version_id)
    request = build_files_request(settings, prompt, sendable, questions, context)
    call, call_answers = ask(client, request, question_keys(questions))
    trace.add("call", tracing.call_data(1, settings, pages, questions, sendable), call.duration_ms)
    count_call(result, 1, call, request_for_trace(request, sendable))
    if call.error:
        result.error = call.error
        return None
    whole = not not_sent
    answers = {}
    for key, answer in call_answers.items():
        answers[key] = (answer, whole)
    return Asked(answers, _shown_for(questions, pages), set())


@dataclass
class Asked:
    """The model's answers about the documents a trial is judged on first."""

    # each answer with whether the model read the whole document when it gave it, by question key
    answers: dict[str, tuple[dict, bool]] = field(default_factory=dict)
    # the pages shown for each question
    shown: dict[str, list[Page]] = field(default_factory=dict)
    # the questions asked again with every page
    widened_keys: set[str] = field(default_factory=set)


@dataclass
class LastDocuments:
    """The documents a set reads last, after the others and only for what those lack (RequirementSet.read_last),
    numbered after the others."""

    pages: list[Page]
    unread: list[str]
    context: dict
    readable: bool


@dataclass
class Inputs:
    """What a check of one trial reads at this moment."""

    # the trial's latest record (its registered information); None: no source gave one
    record: core.CurrentRecord | None
    # the page text of the current versions of its documents of the kinds the requirement set reads
    pages: list[Page]
    # documents of those kinds whose page text is not extracted yet
    unread: list[str]
    # documents of the kinds the set reads, first or last, whose file can't be read: judged without them
    unreadable: list[core.UnreadableDocument]
    # what the model is told about the trial and its documents
    context: dict
    # nothing is unread and at most the setup's allowed pages lack readable text: an answer from every
    # page counts as the whole document
    readable: bool
    # the documents read last, if the set has such kinds
    last: LastDocuments


def check_trial(conn: psycopg.Connection, client: MessagesClient, run_id: int, trial_id: int,
                settings: Settings, prompt: Prompt, requirement_set: RequirementSet,
                confirm: bool = False) -> TrialResult:
    """Judge one trial of the central model against a requirement set, in steps, each in its trace:
    gather the inputs and the questions, ask the model (page text or whole files; questions retrieval
    could not settle are asked again with every page), verify the quotes, judge with the rules, save
    the questions, evidence, judgement, inputs and trace. With `confirm`, a judgement exactly like the
    trial's current one, made without a new model call, confirms that one instead of adding another."""
    waiting = None
    with telemetry.tracer.start_as_current_span("checks.trial") as span:
        span.set_attribute("trialwatch.check.run_id", run_id)
        span.set_attribute("trialwatch.trial.id", trial_id)
        span.set_attribute("trialwatch.check.method", settings.method)
        try:
            result = _check_trial(conn, client, run_id, trial_id, settings, prompt, requirement_set, confirm)
        except llm.Pending as exc:
            # waiting on a batch is not a failure: the span ends without an error
            span.set_attribute("trialwatch.check.waiting", True)
            waiting = exc
        else:
            if result.error:
                # the kind of error only: its text may quote a document
                span.set_attribute("error.type", result.error.split(":", 1)[0])
                span.set_status(StatusCode.ERROR)
            else:
                span.set_attribute("trialwatch.check.label", result.label)
    if waiting is not None:
        raise waiting
    return result


def _check_trial(conn: psycopg.Connection, client: MessagesClient, run_id: int, trial_id: int,
                 settings: Settings, prompt: Prompt, requirement_set: RequirementSet, confirm: bool) -> TrialResult:
    started = time.monotonic()
    result = TrialResult()
    trace = tracing.Trace()
    inputs = _gather(conn, trial_id, settings, requirement_set, result)
    questions = _questions(requirement_set, inputs, trace)
    result.error = _why_not_asked(settings, requirement_set, inputs)
    if result.error:
        _finish_without_answers(conn, run_id, trial_id, requirement_set, questions, inputs, result, trace, started)
        return result
    asked = _ask(conn, client, settings, prompt, requirement_set, trial_id, questions, inputs, result, trace)
    # what was billed is recorded at once, whatever happens to the trial next
    record_calls(conn, run_id, trial_id, result, trace)
    if asked is None:
        _finish_without_answers(conn, run_id, trial_id, requirement_set, questions, inputs, result, trace, started)
        return result
    shown = asked.shown
    widened_keys = asked.widened_keys
    evidence = _verify(questions, asked.answers, inputs.pages, trace)
    shown.update(_second_try(conn, client, settings, prompt, requirement_set, questions, inputs, evidence, result, trace))
    first_evidence = dict(evidence)
    shown.update(_read_last(conn, client, settings, prompt, requirement_set, questions, inputs, evidence, result, trace))
    # the calls of the second try and of the documents read last, if any
    record_calls(conn, run_id, trial_id, result, trace)
    if why_no_answer(result.error) is not None and some_page_readable(inputs.pages):
        # the model gives no answer about the documents read last: the trial is judged on the others, unless it
        # was judged on all of them before
        if _was_read_before(conn, trial_id, requirement_set, result):
            result.error += EARLIER_STAYS
        else:
            result.error = None
    if result.error:
        _finish_without_answers(conn, run_id, trial_id, requirement_set, questions, inputs, result, trace, started)
        return result
    judged, rules_trace = _judge(requirement_set, questions, evidence, first_evidence, result, trace)
    if confirm and _confirms(conn, trial_id, requirement_set, questions, evidence, widened_keys, judged, result):
        checks_db.confirm(conn, run_id, trial_id, result.confirmed)
        return result
    _save(conn, run_id, trial_id, questions, evidence, shown, widened_keys, judged, rules_trace, result, trace, started)
    return result


def _outcome(questions: list[Question], evidence: dict[str, Evidence], widened_keys: set, judged: dict,
             result: TrialResult) -> checks_db.Outcome:
    """What a judgement says, to compare with a stored one: its label and parts, what it read, and each
    question's answer as stored."""
    answers = {}
    for question in questions:
        answers[question.key] = (question.item_text, question.key in widened_keys,
                                 _stored_answer(evidence.get(question.key)))
    return checks_db.Outcome(label=judged["label"], parts=judged["parts"], record_id=result.record_id,
                             document_versions=tuple(sorted(result.document_versions)), answers=answers)


def _confirms(conn: psycopg.Connection, trial_id: int, requirement_set: RequirementSet, questions: list[Question],
              evidence: dict[str, Evidence], widened_keys: set, judged: dict, result: TrialResult) -> bool:
    """Whether this check confirms the trial's current judgement: every model answer it used was an earlier
    call's (nothing new was asked, so there is no new call to trace), and it judged exactly the same.
    Records the confirmation and returns True; else False, and the judgement is saved as a new one."""
    for _number, call, _sent in result.calls:
        if not call.reused:
            return False
    current = checks_db.current_outcome(conn, trial_id, requirement_set.name)
    if current is None:
        return False
    if current.outcome != _outcome(questions, evidence, widened_keys, judged, result):
        return False
    result.confirmed = current.run_id
    return True


def _gather(conn: psycopg.Connection, trial_id: int, settings: Settings, requirement_set: RequirementSet,
            result: TrialResult) -> Inputs:
    """What the check reads at this moment: the latest trial record and the current document versions."""
    record = core.trial_current_record(conn, trial_id)
    kinds = requirement_set.read_first
    pages = core.trial_pages(conn, trial_id, kinds)
    unread = core.unread_documents(conn, trial_id, kinds)
    unreadable = core.unreadable_documents(conn, trial_id, requirement_set.document_kinds)
    last = _gather_last(conn, trial_id, settings, requirement_set.read_last, record, pages)
    if record is not None:
        result.record_id = record.id
    for page in pages + last.pages:
        if page.document_version_id not in result.document_versions:
            result.document_versions.append(page.document_version_id)
    for document in unreadable:
        # a new version of it may be readable: the judgement is outdated then
        result.document_versions.append(document.version_id)
    context = trial_context(conn, trial_id, record, pages)
    # a page without readable text, or a linked document not extracted yet, can't have been read, so
    # then no answer counts as "the whole document"; the setup may allow a page or so (a cover, a
    # signature page) with too few letters
    readable = read_enough(pages, settings.unreadable_pages_allowed) and not unread
    return Inputs(record, pages, unread, unreadable, context, readable, last)


def _gather_last(conn: psycopg.Connection, trial_id: int, settings: Settings, kinds: tuple[str, ...], record,
                 first: list[Page]) -> LastDocuments:
    """The trial's documents of the kinds read last, numbered after those in `first`."""
    documents_before = 0
    for page in first:
        documents_before = max(documents_before, page.doc)
    pages = []
    for page in core.trial_pages(conn, trial_id, kinds):
        pages.append(replace(page, doc=page.doc + documents_before))
    unread = core.unread_documents(conn, trial_id, kinds)
    readable = read_enough(pages, settings.unreadable_pages_allowed) and not unread
    return LastDocuments(pages, unread, trial_context(conn, trial_id, record, pages), readable)


def _questions(requirement_set: RequirementSet, inputs: Inputs, trace: tracing.Trace) -> list[Question]:
    """The questions the requirement set asks of this trial's registered information; the trace's first
    two steps: the questions, and the pages read."""
    questions = []
    if inputs.record is not None:
        questions = requirements.questions_for(requirement_set, inputs.record.registered)
    trace.add("questions", tracing.questions_data(questions, requirement_set, inputs.context, inputs.record))
    trace.add("pages", tracing.pages_data(inputs.pages + inputs.last.pages, inputs.unread + inputs.last.unread,
                                          inputs.readable, [document.title for document in inputs.unreadable]))
    return questions


def _why_not_asked(settings: Settings, requirement_set: RequirementSet, inputs: Inputs) -> str | None:
    """Why the model can't be asked about this trial, or None."""
    if inputs.record is None:
        return "no registered information (no source has given a record for this trial)"
    if settings.method == "files":
        # the files method reads the files themselves (scanned pages too); it checks them when it sends them
        return None
    pages = inputs.pages + inputs.last.pages
    if not pages:
        kinds = ", ".join(requirement_set.document_kinds)
        return f"no page text in documents of the kinds the requirements read ({kinds})"
    if not some_page_readable(pages):
        # a scanned PDF without a text layer: nothing to quote, so no call
        return "no readable page text in its documents (scanned PDF?)"
    return None


def _ask(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
         requirement_set: RequirementSet, trial_id: int, questions: list[Question], inputs: Inputs,
         result: TrialResult, trace: tracing.Trace) -> Asked | None:
    """The model's answers, by the setup's method: page text (retrieved, widened) or whole files. None when a
    call failed; no answers when only the documents read last have text."""
    if not inputs.pages and not inputs.unread and some_page_readable(inputs.last.pages):
        return Asked()
    if settings.method == "files":
        return _ask_with_files(conn, client, settings, prompt, requirement_set, trial_id, questions, inputs.context,
                               inputs.pages, result, trace)
    if not some_page_readable(inputs.pages):
        return Asked()
    return _ask_with_text(conn, client, settings, prompt, requirement_set, questions, inputs.context, inputs.pages,
                          inputs.readable, result, trace)


def _verify(questions: list[Question], answers: dict, pages: list[Page], trace: tracing.Trace
            ) -> dict[str, Evidence]:
    """Each answer as evidence, its quote checked against the page it cites."""
    pages_by_ref = _pages_by_ref(pages)
    items = {question.key: question.item_text for question in questions}
    evidence: dict[str, Evidence] = {}
    for key, answer_and_whole in answers.items():
        answer = answer_and_whole[0]
        whole = answer_and_whole[1]
        evidence[key] = evidence_from_answer(key, answer, whole, pages_by_ref, items)
    trace.add("verification", tracing.verification_data(evidence))
    return evidence


def _still_open(requirement_set: RequirementSet, questions: list[Question], evidence: dict[str, Evidence]
                ) -> list[Question]:
    """The questions the rules leave undecided and a second look may settle: not one its verified answer
    takes out of the judgement (e.g. the result of a stage that never started)."""
    still_open = []
    for question in questions:
        item = evidence.get(question.key)
        if requirements.settle_question(requirement_set, question, item, {}) is not None:
            continue
        if requirements.is_left_out(requirement_set, question, item):
            continue
        still_open.append(question)
    return still_open


def _not_reported(requirement_set: RequirementSet, questions: list[Question], evidence: dict[str, Evidence]
                  ) -> list[Question]:
    """The questions whose answer does not report what they ask for. Nothing found for an optional question is
    no report either: other pages may have it."""
    lacking = []
    for question in questions:
        item = evidence.get(question.key)
        if item is not None:
            # judged as an answer from some of the pages: what "not found" means is not the question here
            item = replace(item, whole=False)
        if requirements.settle_question(requirement_set, question, item, {}) is not True:
            lacking.append(question)
    return lacking


def _second_try(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
                requirement_set: RequirementSet, questions: list[Question], inputs: Inputs,
                evidence: dict[str, Evidence], result: TrialResult, trace: tracing.Trace) -> dict[str, list[Page]]:
    """Ask what is still undecided once more, with the PDF pages themselves (checks/second_try.py). An
    answer that settles its question replaces the first in `evidence`; else the first stays, also when the
    call fails. Returns the pages shown, by the key of each question it settled."""
    if settings.method != "text" or settings.second_try_pages == 0:
        return {}
    asked = _still_open(requirement_set, questions, evidence)
    if not asked:
        return {}
    cited = {}
    for key, item in evidence.items():
        if item.page is not None:
            cited[key] = item.page
    sent = pages_to_send(conn, pages_to_show(conn, inputs.pages, asked, cited, settings))
    if not sent:
        return {}
    shown = []
    for part in sent:
        shown.extend(part.pages)
    files = [part.file for part in sent]
    request = build_files_request(settings, prompt, files, asked, inputs.context)
    call, answers = ask(client, request, question_keys(asked))
    trace.add("second_try", {"questions": question_keys(asked), "pages": tracing.page_refs(shown)})
    trace.add("call", tracing.call_data(3, replace(settings, method="pages"), shown, asked), call.duration_ms)
    count_call(result, 3, call, request_for_trace(request, files, _page_numbers(sent)))
    # seen as pictures, a scanned page is read too: only a page not sent, or a document without text, is missing
    whole = len(shown) == len(inputs.pages) and not inputs.unread
    pages_by_ref = _pages_by_ref(inputs.pages)
    items = {question.key: question.item_text for question in questions}
    settled = {}
    for question in asked:
        if question.key not in answers:
            continue
        answer = answer_with_registered_page(answers[question.key], sent)
        again = _evidence_again(conn, question.key, answer, whole, pages_by_ref, items)
        first = evidence.get(question.key)
        if again.found is False and first is not None and first.found:
            # one look found a passage and the other none: undecided, never "not reported"
            continue
        if requirements.settle_question(requirement_set, question, again, {}) is not None:
            evidence[question.key] = again
            settled[question.key] = shown
    trace.add("verification", tracing.verification_data(evidence))
    return settled


def _read_last(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
               requirement_set: RequirementSet, questions: list[Question], inputs: Inputs,
               evidence: dict[str, Evidence], result: TrialResult, trace: tracing.Trace) -> dict[str, list[Page]]:
    """Look in the documents the set reads last (e.g. study reports) for what the others don't report. A
    result found there takes its question's place in `evidence` and says where it is from; else the first
    answer stays. A trial with no other document is judged on these alone. Returns the pages shown, by the key
    of each question answered from there."""
    asked = []
    for question in _not_reported(requirement_set, questions, evidence):
        if not requirements.is_left_out(requirement_set, question, evidence.get(question.key)):
            asked.append(question)
    if not asked or not some_page_readable(inputs.last.pages):
        return {}
    items = {question.key: question.item_text for question in questions}
    reading = _ask_in_parts(conn, client, settings, prompt, requirement_set, asked, items, inputs.last.context,
                            inputs.last.pages, inputs.last.readable, evidence, result, trace)
    if reading.error:
        # as in widening: judging without the pages not read would call missing what may be on them, so the
        # trial is stored as failed and can be run again (unless the model itself gives no answer: _check_trial)
        result.error = f"documents read last: {reading.error}"
        return {}
    pages_by_ref = _pages_by_ref(inputs.last.pages)
    answered = {}
    for question in asked:
        key = question.key
        if key not in reading.answers:
            continue
        found = evidence_from_answer(key, reading.answers[key], False, pages_by_ref, items)
        whole = reading.whole and not inputs.unread
        if inputs.pages:
            first = evidence.get(key)
            worth = _worth(requirement_set, question, found)
            if worth < LEAVES_IT_OUT or (first is not None and worth <= _worth(requirement_set, question, first)):
                continue
            # what the documents read first lack is still lacking there: only that decides what is missing
            whole = first is not None and first.whole
        only_in = None
        if found.verified:
            only_in = found.page.kind
        evidence[key] = replace(found, whole=whole, only_in=only_in)
        answered[key] = reading.shown[key]
    trace.add("verification", tracing.verification_data(evidence))
    return answered


def _evidence_again(conn: psycopg.Connection, key: str, answer: dict, whole: bool, pages_by_ref: dict[tuple, Page],
                    items: dict[str, str | None]) -> Evidence:
    """The second try's answer as evidence: its quote checked against the page's text, then, when that lacks
    it, against what OCR reads from the page's picture."""
    again = evidence_from_answer(key, answer, whole, pages_by_ref, items)
    if not again.found or again.verified or again.page is None:
        return again
    read = page_read_by_ocr(conn, again.page)
    if read is None:
        return again
    ref = (read.doc, read.page_no)
    from_ocr = evidence_from_answer(key, answer, whole, {ref: read}, items)
    if not from_ocr.verified:
        return again
    return replace(from_ocr, page=again.page, from_picture=True)


def _page_numbers(sent: list[PagesSent]) -> dict[int, list[int]]:
    """The pages sent of each document, by its number."""
    numbers = {}
    for part in sent:
        numbers[part.file.doc] = [page.page_no for page in part.pages]
    return numbers


def _pages_by_ref(pages: list[Page]) -> dict[tuple, Page]:
    """The pages by document and page number, as the model names them."""
    by_ref = {}
    for page in pages:
        by_ref[(page.doc, page.page_no)] = page
    return by_ref


def _judge(requirement_set: RequirementSet, questions: list[Question], evidence: dict[str, Evidence],
           first_evidence: dict[str, Evidence], result: TrialResult, trace: tracing.Trace) -> tuple[dict, dict]:
    """The requirement set's rules on the verified evidence: its parts and label, and how each was set. An
    answer the documents read last changed also says what it was without them (`first_evidence`), as
    `first_answer`: people who read only the others are compared with that (gold/readings)."""
    judged, rules_trace = requirements.judge(requirement_set, questions, evidence)
    first_trace = requirements.judge(requirement_set, questions, first_evidence)[1]
    for key, item in evidence.items():
        if item.only_in is not None and requirement_set.item_answers:
            rules_trace[key]["first_answer"] = first_trace[key]["answer"]
    trace.add("rules", {"requirements": requirement_set.name, "parts": judged["parts"], "label": judged["label"],
                        "trace": rules_trace})
    result.label = judged["label"]
    for item in evidence.values():
        if item.found is True:
            result.evidence += 1
        if item.verified:
            result.verified += 1
    return judged, rules_trace


def _save(conn: psycopg.Connection, run_id: int, trial_id: int, questions: list[Question],
          evidence: dict[str, Evidence], shown: dict[str, list[Page]], widened_keys: set, judged: dict,
          rules_trace: dict, result: TrialResult, trace: tracing.Trace, started: float) -> None:
    """The questions with the pages shown for each, the evidence, the judgement and the trace, at once."""
    with conn.transaction():
        for question in questions:
            widened = question.key in widened_keys
            sent_pages = shown.get(question.key, [])
            answer = _stored_answer(evidence.get(question.key))
            evidence_id = checks_db.save_answer(conn, run_id, trial_id, question.key, question.item_text,
                                                tracing.page_refs(sent_pages), widened, answer)
            if evidence_id is not None and question.key in rules_trace:
                rules_trace[question.key]["evidence_id"] = evidence_id
        _save_judgement(conn, run_id, trial_id, judged, result, started)
        checks_db.save_steps(conn, run_id, trial_id, trace.steps)


def _stored_answer(item: Evidence | None) -> checks_db.Answer | None:
    """The model's answer as it is stored: empty text and a missing page as NULL; None for no answer."""
    if item is None:
        return None
    quote = None
    if item.quote:
        quote = item.quote
    note = None
    if item.note:
        note = item.note
    version_id = None
    file_sha256 = None
    page_no = None
    if item.page:
        version_id = item.page.document_version_id
        file_sha256 = item.page.file
        page_no = item.page.page_no
    return checks_db.Answer(found=item.found, kind=item.kind, quote=quote, document_version_id=version_id,
                            file_sha256=file_sha256, page_no=page_no, note=note, verified=item.verified)


def _finish_without_answers(conn: psycopg.Connection, run_id: int, trial_id: int, requirement_set: RequirementSet,
                            questions: list[Question], inputs: Inputs, result: TrialResult, trace: tracing.Trace,
                            started: float) -> None:
    """End the check of a trial that gave no answers (`result.error` says why). When the trial can't be read,
    every item counts as not reported (ADR-012), unless it was judged from the same documents before: then
    that judgement stays. Any other failure (an outage, say) says nothing about the trial: it is stored as
    failed."""
    unread = _why_unread(conn, trial_id, requirement_set, inputs, result.error)
    if unread is None:
        _finish_failed(conn, run_id, trial_id, result, trace, started)
        return
    if _was_read_before(conn, trial_id, requirement_set, result):
        if not result.error.endswith(EARLIER_STAYS):
            result.error += EARLIER_STAYS
        _finish_failed(conn, run_id, trial_id, result, trace, started)
        return
    trace.add("error", {"error": result.error})
    result.error = None
    result.unread = unread
    judged, rules_trace = requirements.none_reported(requirement_set, questions)
    trace.add("rules", {"requirements": requirement_set.name, "parts": judged["parts"], "label": judged["label"],
                        "trace": rules_trace})
    result.label = judged["label"]
    _save(conn, run_id, trial_id, questions, {}, {}, set(), judged, rules_trace, result, trace, started)


def _why_unread(conn: psycopg.Connection, trial_id: int, requirement_set: RequirementSet, inputs: Inputs,
                error: str) -> str | None:
    """Why the trial can't be read, in words for the public; None when the failure is not the trial's, or may
    pass: a document not read yet, or a scan OCR has not looked at yet."""
    refused = why_no_answer(error)
    if refused is not None:
        return refused
    pages = inputs.pages + inputs.last.pages
    if inputs.record is None or inputs.unread or inputs.last.unread or some_page_readable(pages):
        return None
    if pages:
        kinds = requirement_set.document_kinds
        if core.ocr_not_tried(conn, trial_id, kinds, config.ocr_max_pages(), ocr.LOOKS_FOR):
            return None
        return "Its results documents have no text that can be read."
    if not inputs.unreadable:
        # it has no results document at all
        return None
    reasons = []
    for document in inputs.unreadable:
        reasons.append(document.why)
    if all("the file is cut short" in reason for reason in reasons):
        return "The file in the register is cut short."
    if all("not a PDF" in reason for reason in reasons):
        return "The file in the register is not a PDF."
    return "The file in the register can't be opened."


def _was_read_before(conn: psycopg.Connection, trial_id: int, requirement_set: RequirementSet,
                     result: TrialResult) -> bool:
    """Whether the trial's current judgement was made from the document versions it has now."""
    current = checks_db.current_outcome(conn, trial_id, requirement_set.name)
    if current is None:
        return False
    return current.outcome.document_versions == tuple(sorted(result.document_versions))


def _finish_failed(conn: psycopg.Connection, run_id: int, trial_id: int, result: TrialResult, trace: tracing.Trace,
                   started: float) -> None:
    trace.add("error", {"error": result.error})
    with conn.transaction():
        _save_judgement(conn, run_id, trial_id, None, result, started)
        checks_db.save_steps(conn, run_id, trial_id, trace.steps)


def _save_judgement(conn: psycopg.Connection, run_id: int, trial_id: int, judged: dict | None,
                    result: TrialResult, started: float) -> None:
    """The judgement; its rules' trace is its rules step, its calls core.llm_call."""
    # a trial that failed before judging is stored with no parts and no label
    parts = {}
    label = None
    if judged:
        parts = judged["parts"]
        label = judged["label"]
    checks_db.save_judgement(conn, run_id, trial_id, parts=parts, label=label, served_by=result.served_by,
                             record_id=result.record_id, document_versions=result.document_versions,
                             duration_ms=_milliseconds_since(started), error=result.error, unread=result.unread)


# --- a run -----------------------------------------------------------------------------------

@dataclass
class RunSummary:
    # None when no trial was left to check (no run was started)
    run_id: int | None
    labels: dict[str, int] = field(default_factory=dict)
    # trials left out because their evidence is not complete and current: name -> why (unready=SKIP)
    skipped: dict[str, str] = field(default_factory=dict)
    # trial name (EU CT number where there is one) -> error
    failed: dict[str, str] = field(default_factory=dict)
    # trial name -> why it could not be read: judged, every item not reported (counted in `labels` too)
    unread: dict[str, str] = field(default_factory=dict)
    evidence: int = 0
    verified: int = 0
    widened: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    # what the run's model calls cost (priced ones), and how many ran on a model not in the price list
    cost_usd: Decimal = Decimal(0)
    unpriced_calls: int = 0
    # trials judged exactly as their current judgement, which the run confirmed instead (reuse)
    confirmed: int = 0

    def summary(self) -> str:
        if self.run_id is None:
            return f"no run: no trial left to check ({len(self.skipped)} skipped, their evidence not complete)"
        label_counts = []
        for label, count in sorted(self.labels.items()):
            label_counts.append(f"{label} {count}")
        unchanged = ""
        if self.confirmed:
            unchanged = f"; unchanged (confirmed) {self.confirmed}"
        if self.unread:
            unchanged += f"; could not be read (0%) {len(self.unread)}"
        return (f"run {self.run_id}: {', '.join(label_counts) or 'no new judgement'}{unchanged}; failed "
                f"{len(self.failed)}; evidence quotes "
                f"{self.evidence}, verified on the page {self.verified}; questions widened to every page "
                f"{self.widened}; tokens in {self.input_tokens:,}, out {self.output_tokens:,}; "
                f"cost {llm.dollars(self.cost_usd)}{self._unpriced()}")

    def _unpriced(self) -> str:
        if not self.unpriced_calls:
            return ""
        return f" (+{self.unpriced_calls} calls on models not in the price list)"


class NotReady(ValueError):
    """Some trials' evidence is not complete and current at every source that holds them (ADR-005,
    trials/readiness.py not_ready)."""

    def __init__(self, reasons: dict[str, str]) -> None:
        listed = []
        for name, reason in reasons.items():
            listed.append(f"{name} ({reason})")
        super().__init__(f"not checked, their evidence is not complete: {'; '.join(listed)}")
        self.reasons = reasons


def _checkable(conn: psycopg.Connection, trial_ids: Iterable[int], requirement_set: RequirementSet, unready: str,
               summary: RunSummary, progress: Progress) -> list[int]:
    """The trials to check, each once: every one, when all are ready; else NotReady (REFUSE), or the ready
    ones with the others in the summary's `skipped` (SKIP)."""
    wanted = []
    for trial_id in trial_ids:
        if trial_id not in wanted:
            wanted.append(trial_id)
    if unready == REFUSE:
        refuse_unready(conn, wanted, requirement_set)
        return wanted
    reasons = readiness.not_ready(conn, wanted, requirement_set.document_kinds)
    if not reasons:
        return wanted
    names = core.trial_names(conn, list(reasons))
    ready = []
    for trial_id in wanted:
        if trial_id in reasons:
            summary.skipped[names[trial_id]] = reasons[trial_id]
            report(progress, f"skipped {names[trial_id]}: {reasons[trial_id]}")
        else:
            ready.append(trial_id)
    return ready


def refuse_unready(conn: psycopg.Connection, trial_ids: list[int], requirement_set: RequirementSet) -> None:
    """Raise NotReady when one of these trials may not be checked against the set yet."""
    reasons = readiness.not_ready(conn, trial_ids, requirement_set.document_kinds)
    if not reasons:
        return
    names = core.trial_names(conn, list(reasons))
    by_name = {}
    for trial_id, reason in reasons.items():
        by_name[names[trial_id]] = reason
    raise NotReady(by_name)


# What run() does with a trial whose evidence is not complete and current (trials/readiness.py)
# a person asked for it: nothing is sent, NotReady says why (the command line, a person's job)
REFUSE = "refuse"
# chosen by TrialWatch or for an evaluation: left out, the summary says why (the refresh, gold eval)
SKIP = "skip"


def run(conn: psycopg.Connection, client: MessagesClient, trial_ids: Iterable[int], settings: Settings,
        prompt: Prompt | None = None, progress: Progress = None, requirement_set: RequirementSet | None = None,
        should_stop: Callable[[], bool] | None = None, unready: str = REFUSE, reuse: bool = False) -> RunSummary:
    """The check's one entry point, for the command line, jobs and gold evaluations alike: judge each
    trial (core.trial ids, each once) in one run, as the session's actor, with a named setup's settings
    (checks/settings.py), its prompt and its requirement set (or the ones given). A trial whose evidence
    is not complete and current is refused (NotReady, before anything is sent) or skipped (`unready`);
    with no trial left, no run is started. `should_stop` is asked between trials. With `reuse` (the
    refresh), a request the model was already asked is answered from its record (llm.RecordedAnswers) and
    a trial judged exactly as before confirms its judgement instead of adding the same one again."""
    if prompt is None:
        prompt = load_prompt(settings.prompt)
    if requirement_set is None:
        requirement_set = requirements.load(settings.requirements)
    summary = RunSummary(None)
    wanted = _checkable(conn, trial_ids, requirement_set, unready, summary, progress)
    if not wanted:
        report(progress, summary.summary())
        return summary
    names = core.trial_names(conn, wanted)
    # runs whose process died are closed first, so they never look as if they were still going
    close_abandoned_runs(conn, client)
    run_id =checks_db.start_run(
        conn, model=settings.model, effort=settings.effort, prompt=prompt.name,
        prompt_sha256=prompt.sha256, prompt_text=prompt.text, requirements=requirement_set.name,
        requirements_sha256=requirement_set.sha256, requirements_text=requirement_set.text, params={**settings.params(), "code": fingerprint.code()},
    )
    summary.run_id = run_id
    report(progress, f"run {run_id} started")
    asking = client
    if reuse:
        asking = llm.RecordedAnswers(client, conn, OPERATION)
    status = "stopped"
    stop_error = None
    try:
        stopped = False
        for number, trial_id in enumerate(wanted, start=1):
            if should_stop is not None and should_stop():
                stopped = True
                report(progress, "stopped: the trials judged so far are kept")
                break
            name = names[trial_id]
            trial_result = check_trial(conn, asking, run_id, trial_id, settings, prompt, requirement_set,
                                       confirm=reuse)
            _report_trial(progress, f"{number}/{len(wanted)}", name, trial_result)
            count_done(number, len(wanted))
            _add_trial(summary, name, trial_result)
        if stopped:
            status = "stopped"
        elif summary.failed:
            status = "failed"
        else:
            status = "succeeded"
    except BaseException as exc:
        # e.g. bad credentials or Ctrl-C: the run is closed as stopped, so it never looks complete
        stop_error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        judged = 0
        for count in summary.labels.values():
            judged += count
        trials = judged + summary.confirmed + len(summary.failed)
        # every judgement it made is public now, also when the run stopped part-way (ADR-007)
        checks_db.finish_run(conn, run_id, status=status, error=stop_error, trials=trials, errors=len(summary.failed))
    return summary


def close_abandoned_runs(conn: psycopg.Connection, client: MessagesClient) -> None:
    """Close the runs nobody will take back (checks_db.close_abandoned_runs); a batched one's batches are
    settled: those that ended collected (billed), the others cancelled."""
    for run_id in checks_db.close_abandoned_runs(conn):
        batching.settle(conn, client, batches_db.batches_of_run(conn, check_run_id=run_id), OPERATION)


def _report_trial(progress: Progress, position: str, name: str, trial_result: TrialResult) -> None:
    if trial_result.error:
        report(progress, f"{position} {name}: error: {trial_result.error}")
    elif trial_result.confirmed is not None:
        report(progress, f"{position} {name}: {trial_result.label}, unchanged (as run {trial_result.confirmed})")
    elif trial_result.unread is not None:
        report(progress, f"{position} {name}: could not be read, so nothing counts as reported: {trial_result.unread}")
    else:
        report(progress, f"{position} {name}: {trial_result.label}")


def _add_trial(summary: RunSummary, name: str, trial_result: TrialResult) -> None:
    """A trial's outcome, tokens and cost added to the run's summary."""
    summary.input_tokens += trial_result.input_tokens
    summary.output_tokens += trial_result.output_tokens
    summary.cache_write_tokens += trial_result.cache_write_tokens
    summary.cache_read_tokens += trial_result.cache_read_tokens
    billed = trial_costs(trial_result)
    summary.cost_usd += llm.total_cost(billed)
    summary.unpriced_calls += llm.unpriced_count(billed)
    summary.evidence += trial_result.evidence
    summary.verified += trial_result.verified
    summary.widened += trial_result.widened
    if trial_result.error:
        summary.failed[name] = trial_result.error
    elif trial_result.confirmed is not None:
        summary.confirmed += 1
    else:
        if trial_result.label not in summary.labels:
            summary.labels[trial_result.label] = 0
        summary.labels[trial_result.label] += 1
        if trial_result.unread is not None:
            summary.unread[name] = trial_result.unread


# --- a run in Message Batches (ADR-009) ------------------------------------------------------------

@dataclass(frozen=True)
class Held:
    """A batched run did not send its next batch: it may cost more than the spending cap leaves."""

    estimated_usd: Decimal


def run_batched(conn: psycopg.Connection, client: MessagesClient, trial_ids: Iterable[int], settings: Settings,
                state: dict, prompt: Prompt | None = None, progress: Progress = None,
                requirement_set: RequirementSet | None = None, should_stop: Callable[[], bool] | None = None,
                unready: str = REFUSE, capped: bool = False, foreground: bool = False,
                keep: Callable[[dict], None] | None = None, reuse: bool = False) -> "RunSummary | batching.Waiting | Held":
    """run() with the model's calls sent in Message Batches, at batch prices: the same judgements, saved
    the same way, in rounds (batching.py). `state` is what earlier rounds kept (its run and its trials);
    it is filled in here, and `keep` is given it whenever it changes (the run started, a batch sent), so
    the caller keeps it even if a round fails. Returns the run's summary once every trial is judged; else
    the batch the run waits on (Waiting: the run waits too, and its job comes back when Anthropic has
    answered), or Held when the next batch may take this month's spend over the cap (`capped`). In the
    `foreground` (the command line) it waits here instead, until the run ends. A run taken back whose
    prompt, requirement set, model or effort is no longer the setup's is ended, and a new one starts: a
    run's judgements are made with the texts it records."""
    if prompt is None:
        prompt = load_prompt(settings.prompt)
    if requirement_set is None:
        requirement_set = requirements.load(settings.requirements)
    if "run_id" in state:
        problem = _why_not_taken_back(conn, state["run_id"], settings, prompt, requirement_set)
        if problem is not None:
            report(progress, f"run {state['run_id']} {problem}: a new run starts")
            _end_run_early(conn, client, state["run_id"], f"{problem} while it waited on a batch")
            state.clear()
    if "run_id" not in state:
        summary = RunSummary(None)
        wanted = _checkable(conn, trial_ids, requirement_set, unready, summary, progress)
        if not wanted:
            report(progress, summary.summary())
            return summary
        _start_batched_run(conn, client, settings, prompt, requirement_set, wanted, state, progress)
        state["skipped"] = dict(summary.skipped)
        state["reuse"] = reuse
        if keep is not None:
            keep(state)
    run_id = state["run_id"]
    try:
        outcome = _batched_rounds(conn, client, run_id, settings, prompt, requirement_set, state, progress,
                                  should_stop, capped, foreground, keep)
    except BaseException as exc:
        if foreground:
            # nothing comes back for it later: its batches are settled and the run closed, as run() does
            _end_run_early(conn, client, run_id, f"{type(exc).__name__}: {exc}")
        else:
            # the job tries again later and takes the run back where it was
            checks_db.wait_run(conn, run_id)
        raise
    if not isinstance(outcome, bool):
        checks_db.wait_run(conn, run_id)
        return outcome
    return _finish_batched_run(conn, run_id, state, progress, stopped=outcome)


def _why_not_taken_back(conn: psycopg.Connection, run_id: int, settings: Settings, prompt: Prompt,
                        requirement_set: RequirementSet) -> str | None:
    """Why a batched run can't go on (it was closed, or what it judges with changed), or None: then it
    is this session's again (running, its lock held)."""
    kept = checks_db.run_identity(conn, run_id)
    if kept is None or kept.status not in ("running", "waiting"):
        return "was closed"
    if bytes(kept.prompt_sha256) != prompt.sha256 or bytes(kept.requirements_sha256) != requirement_set.sha256:
        return "has another prompt or requirement set than the setup now"
    if kept.model != settings.model or kept.effort != settings.effort:
        return "has another model or effort than the setup now"
    if checks_db.resume_run(conn, run_id) is None:
        return "was closed"
    return None


def stop_run(conn: psycopg.Connection, client: MessagesClient, run_id: int, why: str) -> None:
    """End a batched run now (the spending cap was reached): see _end_run_early."""
    _end_run_early(conn, client, run_id, why)


def _end_run_early(conn: psycopg.Connection, client: MessagesClient, run_id: int, why: str) -> None:
    """A batched run that ends before its rounds do: its ended batches are collected (billed), the others
    cancelled; if it is still open, it is closed as stopped, which makes its judgements public, as run() does
    with a run that stopped part-way."""
    batching.settle(conn, client, batches_db.batches_of_run(conn, check_run_id=run_id), OPERATION)
    if checks_db.resume_run(conn, run_id) is None:
        return
    judgements = checks_db.judgements(conn, run_id)
    errors = 0
    for judgement in judgements.values():
        if judgement.error:
            errors += 1
    checks_db.finish_run(conn, run_id, status="stopped", error=why, trials=len(judgements), errors=errors)


def _start_batched_run(conn: psycopg.Connection, client: MessagesClient, settings: Settings, prompt: Prompt,
                       requirement_set: RequirementSet, wanted: list[int], state: dict, progress: Progress) -> None:
    close_abandoned_runs(conn, client)
    run_id = checks_db.start_run(
        conn, model=settings.model, effort=settings.effort, prompt=prompt.name,
        prompt_sha256=prompt.sha256, prompt_text=prompt.text, requirements=requirement_set.name,
        requirements_sha256=requirement_set.sha256, requirements_text=requirement_set.text, params={**settings.params(), "code": fingerprint.code()},
    )
    state["run_id"] = run_id
    state["trials"] = wanted
    state["evidence"] = 0
    state["verified"] = 0
    state["widened"] = 0
    report(progress, f"run {run_id} started: {len(wanted)} trials, the model's calls in batches")


def _batched_rounds(conn: psycopg.Connection, client: MessagesClient, run_id: int, settings: Settings,
                    prompt: Prompt, requirement_set: RequirementSet, state: dict, progress: Progress,
                    should_stop: Callable[[], bool] | None, capped: bool, foreground: bool,
                    keep: Callable[[dict], None] | None) -> "bool | batching.Waiting | Held":
    """Rounds until every trial is judged (returns whether it stopped first), or until the run must wait
    on a batch (Waiting) or the cap (Held). In the foreground it waits for each batch here."""
    while True:
        outcome = _batched_round(conn, client, run_id, settings, prompt, requirement_set, state, progress,
                                 should_stop, capped, keep)
        if foreground and isinstance(outcome, batching.Waiting):
            batching.wait_here(conn, client, outcome, progress)
            continue
        return outcome


def _batched_round(conn: psycopg.Connection, client: MessagesClient, run_id: int, settings: Settings,
                   prompt: Prompt, requirement_set: RequirementSet, state: dict, progress: Progress,
                   should_stop: Callable[[], bool] | None, capped: bool,
                   keep: Callable[[dict], None] | None) -> "bool | batching.Waiting | Held":
    """One round: the trials not judged yet, from the answers of the run's batches (recorded as they are
    collected); the requests still unanswered go into the next batches, sent whenever batching.MOST_KEPT_BYTES
    of them are waiting and at the end."""
    batches = batches_db.batches_of_run(conn, check_run_id=run_id)
    answers, sends, running = batching.answers(conn, client, batches, OPERATION)
    if running is not None:
        return batching.Waiting(running.id, running.provider_batch_id, running.round, running.request_count)
    state.pop("held_usd", None)
    replay = llm.BatchReplay(answers, sends, client, conn)
    asking = replay
    if state.get("reuse"):
        asking = llm.RecordedAnswers(replay, conn, OPERATION)
    wanted = state["trials"]
    names = core.trial_names(conn, wanted)
    judged = checks_db.judged_trials(conn, run_id)
    round_number = batching.next_round(batches)
    # the round's last batch so far, or Held when the cap had no room for its first
    sent: batching.Waiting | Held | None = None
    stopped = False
    for number, trial_id in enumerate(wanted, start=1):
        if trial_id in judged:
            continue
        if should_stop is not None and should_stop():
            stopped = True
            report(progress, "stopped: the trials judged so far are kept")
            break
        replay.begin(trial_id)
        # a beat for each trial gone through, waiting or judged: a long round is not a stuck job
        count_done(number, len(wanted))
        try:
            trial_result = check_trial(conn, asking, run_id, trial_id, settings, prompt, requirement_set,
                                       confirm=bool(state.get("reuse")))
        except llm.Pending:
            # its next call goes into the next batch
            if replay.pending_bytes < batching.MOST_KEPT_BYTES:
                continue
            sent, all_sent = _send_portion(conn, client, run_id, replay.take_pending(), round_number, sent, state,
                                           progress, capped, keep)
            if not all_sent:
                return sent
            continue
        _report_trial(progress, f"{number}/{len(wanted)}", names[trial_id], trial_result)
        state["evidence"] += trial_result.evidence
        state["verified"] += trial_result.verified
        state["widened"] += trial_result.widened
    if stopped:
        if sent is not None:
            # what this round sent already is cancelled: nobody will come back for its answers
            batching.settle(conn, client, batches_db.batches_of_run(conn, check_run_id=run_id), OPERATION)
        return True
    if replay.pending:
        sent, _ = _send_portion(conn, client, run_id, replay.take_pending(), round_number, sent, state, progress,
                                capped, keep)
    if sent is None:
        return False
    return sent


def _send_portion(conn: psycopg.Connection, client: MessagesClient, run_id: int, pending: list[llm.PendingRequest],
                  round_number: int, sent: batching.Waiting | None, state: dict, progress: Progress, capped: bool,
                  keep: Callable[[dict], None] | None) -> "tuple[batching.Waiting | Held, bool]":
    """Send these requests, as many as the spending cap has room for: the batch the run waits on now, and
    whether all of them were sent. `sent` is what the round sent before: without room for even one request
    the run waits on that, or, when there is none, is Held."""
    costs = [batching.cost_of(asked.request, expected_output_tokens(asked.request)) for asked in pending]
    fitting = len(pending)
    if capped:
        fitting = batching.within_cap(conn, costs)
    if fitting == 0 and sent is None:
        estimated = sum(costs, Decimal(0))
        # kept with the job: it is let go again only once the cap leaves room for this (jobs_db.resume_held)
        state["held_usd"] = str(estimated)
        return Held(estimated), False
    if fitting < len(pending):
        report(progress, f"the spending cap has room for {fitting} of {len(pending)} requests: the others wait "
                         "for what the ones sent really cost")
    if fitting == 0:
        return sent, False
    estimated = sum(costs[:fitting], Decimal(0))
    if keep is not None:
        # what the round counted is kept before sending: a failed send is tried again from here
        keep(state)
    waiting = batching.submit(conn, client, pending[:fitting], OPERATION, round_number, estimated,
                              check_run_id=run_id)
    report(progress, f"round {waiting.round}: {fitting} requests sent in batch {waiting.provider_batch_id} "
                     f"(about {llm.dollars(estimated)}); the run waits for its answers")
    return waiting, fitting == len(pending)


def _finish_batched_run(conn: psycopg.Connection, run_id: int, state: dict, progress: Progress,
                        stopped: bool) -> RunSummary:
    """Close the run, which makes its judgements public, as run() does; its summary is read from what it saved."""
    summary = RunSummary(run_id)
    wanted = state["trials"]
    names = core.trial_names(conn, wanted)
    summary.skipped = dict(state.get("skipped", {}))
    judgements = checks_db.judgements(conn, run_id)
    for trial_id, judgement in judgements.items():
        name = names.get(trial_id, str(trial_id))
        if judgement.error:
            summary.failed[name] = judgement.error
        else:
            if judgement.label not in summary.labels:
                summary.labels[judgement.label] = 0
            summary.labels[judgement.label] += 1
            if judgement.unread is not None:
                summary.unread[name] = judgement.unread
    totals = batches_db.call_totals(conn, check_run_id=run_id)
    summary.input_tokens = totals.input_tokens
    summary.output_tokens = totals.output_tokens
    summary.cache_write_tokens = totals.cache_write_tokens
    summary.cache_read_tokens = totals.cache_read_tokens
    summary.cost_usd = totals.cost_usd
    summary.unpriced_calls = totals.unpriced_attempts
    summary.evidence = state.get("evidence", 0)
    summary.verified = state.get("verified", 0)
    summary.widened = state.get("widened", 0)
    summary.confirmed = len(checks_db.confirmed_trials(conn, run_id))
    status = "succeeded"
    if stopped:
        status = "stopped"
    elif summary.failed:
        status = "failed"
    checks_db.finish_run(conn, run_id, status=status, error=None, trials=len(judgements) + summary.confirmed,
                         errors=len(summary.failed))
    return summary

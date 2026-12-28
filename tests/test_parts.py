"""Documents too long for one request, read part by part (checks/parts.py), and the documents a requirement set
reads last: study reports, for what a results summary lacks (the 24 items of Annex IV)."""

import re
from types import SimpleNamespace

import anthropic
import pytest
from conftest import small_settings
from test_evidence import CT, FILLER, PROMPT, SET, FakeClient, answer, api_error, readable
from test_publication import finish
from test_sources_ctis import FakeCtis

from trialwatch.checks import evidence as ev
from trialwatch.checks import parts, requirements
from trialwatch.checks.requirements import Question
from trialwatch.db import checks as checks_db
from trialwatch.db import core, overview
from trialwatch.gold import readings
from trialwatch.sources import ctis
from trialwatch.trials import ingest

ANNEX = requirements.load("annex-iv")
SUMMARY = "00000000-0000-4000-8000-000000000103"
REPORT = "00000000-0000-4000-8000-000000000045"
KINDS_OF = {SUMMARY: "103", REPORT: "45"}
PAGE = re.compile(r'<page number="(\d+)">\n(.*?)\n</page>', re.DOTALL)
DOCUMENT = re.compile(r'<document number="(\d+)" title="[^"]*">\n(.*?)\n</document>', re.DOTALL)
# One page's text is about this long, so this many characters are a part of two pages
TWO_PAGES = 2 * (len(FILLER) + 100)
IN_PARTS = {"whole_pages": 0, "top_k": 1, "max_text_chars": TWO_PAGES, "second_try_pages": 0}


class Reader(FakeClient):
    """A model that reads: it answers a question when the passage that answers it (`passages`, by question
    key: the quote and its kind) is on a page it is shown, and "no" otherwise."""

    def __init__(self, passages, fail_at=None, cut_off_at=None, refuse_from=None):
        super().__init__()
        self.passages = passages
        # the call, by its number, that fails
        self.fail_at = fail_at
        # the call, by its number, whose answer is longer than the room it has
        self.cut_off_at = cut_off_at
        # the first call, by its number, it refuses, and every one after
        self.refuse_from = refuse_from

    def create(self, **request):
        self.requests.append(request)
        if len(self.requests) == self.fail_at:
            raise api_error(anthropic.InternalServerError, "overloaded")
        if len(self.requests) == self.cut_off_at:
            return self.message([], "max_tokens")
        if self.refuse_from is not None and len(self.requests) >= self.refuse_from:
            return self.message([], "refusal")
        return self.message(self.read(request), "end_turn")

    def read(self, request):
        text = request["messages"][0]["content"]
        if not isinstance(text, str):
            # the files method: this model finds nothing in the files
            return []
        answers = []
        for key in asked_in(request):
            found = answer(key, found=False, kind="other")
            for quote, kind in self.passages.get(key, []):
                for document, page in pages_in(text, quote):
                    found = answer(key, quote=quote, page=page, kind=kind)
                    found["document"] = document
            answers.append(found)
        return answers


def pages_in(text, quote):
    """The document and page numbers of the pages sent that have this quote."""
    found = []
    for document in DOCUMENT.finditer(text):
        for page in PAGE.finditer(document.group(2)):
            if quote in page.group(2):
                found.append((int(document.group(1)), int(page.group(1))))
    return found


def asked_in(request):
    """The keys of the questions a request asks."""
    questions = request["messages"][0]["content"].rpartition("Answer each of these questions once, by its key:")[2]
    return re.findall(r"^- (\S+?): ", questions, re.MULTILINE)


def pages_sent(request):
    return pages_in(request["messages"][0]["content"], "Lorem ipsum")


def seed_documents(conn, pages_of, ct_number=CT):
    """A trial with these documents: each one's page texts by its CTIS id (SUMMARY, REPORT),
    or None for a file that can't be read."""
    core.act_as(conn, "test-person")
    documents = []
    for uuid in pages_of:
        documents.append(
            {
                "uuid": uuid,
                "documentType": KINDS_OF[uuid],
                "fileType": "PDF",
                "title": f"Document {KINDS_OF[uuid]}",
                "systemVersion": "1",
            }
        )
    endpoints = [{"id": 11, "number": 1, "endPoint": "Pain score at week twelve"}]
    record = {
        "ctNumber": ct_number,
        "documents": documents,
        "authorizedApplication": {
            "authorizedPartI": {"trialDetails": {"trialInformation": {"endPoint": {"primaryEndPoints": endpoints}}}}
        },
    }

    def extract(content):
        for uuid, pages in pages_of.items():
            if uuid.encode() in content and pages is None:
                raise ValueError("damaged")
            if uuid.encode() in content:
                return list(pages)
        raise AssertionError("an unknown document")

    source = core.registered_source(conn, "ctis")
    result = ingest.transfer(conn, source, ctis.CtisAdapter(FakeCtis(record)), [ct_number], extract=extract)
    assert result.statuses == {ct_number: "complete"}
    return core.trials_with_scheme(conn, "eu-ct", [ct_number])[ct_number]


def start(conn, requirement_set):
    return checks_db.start_run(
        conn,
        model="claude-test",
        effort="low",
        prompt=PROMPT.name,
        prompt_sha256=PROMPT.sha256,
        prompt_text=PROMPT.text,
        requirements=requirement_set.name,
        requirements_sha256=requirement_set.sha256,
        requirements_text=requirement_set.text,
        params={},
    )


def check(conn, client, trial, requirement_set, pages_in_parts=600):
    """The trial's check in a run of its own: its result, its judgement as stored, and the run."""
    settings = small_settings({**IN_PARTS, "requirements": requirement_set.name, "pages_in_parts": pages_in_parts})
    run_id = start(conn, requirement_set)
    result = ev.check_trial(conn, client, run_id, trial, settings, PROMPT, requirement_set)
    finish(conn, run_id)
    return result, checks_db.judgements(conn, run_id)[trial], run_id


def steps(conn, run_id, name):
    rows = conn.execute(
        "SELECT data FROM checks.step WHERE run_id = %s AND name = %s ORDER BY seq", (run_id, name)
    ).fetchall()
    return [row[0] for row in rows]


def rule_of(conn, run_id, key):
    return steps(conn, run_id, "rules")[0]["trace"][key]["rule"]


RESULT = "Pain score at week twelve: mean 3.1 vs 4.6"
LONG_REPORT = readable(
    [
        "Title page",
        "Contents",
        "Methods. The pain score was measured at week twelve.",
        "Overall 24 participants were randomised.",
        "Listing one",
        "Listing two",
        RESULT,
        "Listing three",
    ]
)
FACTS = {
    "participants": [("24 participants were randomised", "numeric_result")],
    "endpoint:11": [(RESULT, "numeric_result")],
}


# --- which pages come next ------------------------------------------------------------------------


@pytest.fixture
def report_pages(conn):
    trial = seed_documents(conn, {REPORT: LONG_REPORT})
    return core.trial_pages(conn, trial, ["study-report"])


PAIN = Question("pain", "outcomes", "What is the pain score?", "numeric_result", search=("score", "week", "twelve"))


def numbers(pages):
    return [page.page_no for page in pages]


def test_the_best_pages_come_first_and_no_page_twice(conn, report_pages):
    settings = small_settings({"max_text_chars": TWO_PAGES})
    best = parts.best_places(conn, report_pages, [PAIN], settings)
    read = set()
    order = []
    while part := parts.next_part(report_pages, read, best, [PAIN], settings):
        assert len(part) <= 2 and numbers(part) == sorted(numbers(part))
        assert not parts.places_of(part) & read
        read.update(parts.places_of(part))
        order.append(numbers(part))
    assert read == parts.places_of(report_pages)
    # both pages with the words searched for, before a page without them
    assert {3, 7} <= set(order[0] + order[1])


def test_no_more_pages_than_the_setup_allows_are_read(conn, report_pages):
    """The best page (3), with the pages after and before it."""
    settings = small_settings({"max_text_chars": 1_000_000, "pages_in_parts": 3})
    best = parts.best_places(conn, report_pages, [PAIN], settings)
    part = parts.next_part(report_pages, set(), best, [PAIN], settings)
    assert numbers(part) == [2, 3, 4]
    assert parts.next_part(report_pages, parts.places_of(part), best, [PAIN], settings) == []


def test_a_page_longer_than_a_part_is_a_part_of_its_own(conn, report_pages):
    settings = small_settings({"max_text_chars": 10})
    best = parts.best_places(conn, report_pages, [PAIN], settings)
    assert len(parts.next_part(report_pages, set(), best, [PAIN], settings)) == 1


# --- a long document of the kinds read first --------------------------------------------------------


def test_a_long_document_is_read_in_parts_until_every_question_is_settled(conn):
    trial = seed_documents(conn, {REPORT: LONG_REPORT})
    client = Reader({**FACTS, "cancelled": []})
    result, judgement, run_id = check(conn, client, trial, SET)
    # nobody says the trial enrolled no one: only the whole document proves that, so every page is read
    assert (judgement.label, judgement.parts["outcomes"]) == ("full", True)
    read = steps(conn, run_id, "parts")[0]
    assert (read["pages_read"], read["pages"], read["open"]) == (8, 8, ["cancelled"])
    # what is settled is not asked again
    assert asked_in(client.requests[-1]) == ["cancelled"]
    # every call has a number of its own: 1 the first, 5 and on the parts
    calls = [step["call"] for step in steps(conn, run_id, "call")]
    assert calls == [1] + list(range(ev.LONGER_CALL + 1, ev.LONGER_CALL + len(calls)))
    assert len(result.calls) == len(calls)


def test_not_found_in_some_of_the_pages_is_undecided(conn):
    trial = seed_documents(conn, {REPORT: LONG_REPORT})
    nothing = Reader({"participants": FACTS["participants"]})
    _result, judgement, run_id = check(conn, nothing, trial, SET, pages_in_parts=6)
    assert steps(conn, run_id, "parts")[0]["pages_read"] == 6
    assert judgement.label == "undecided"
    assert rule_of(conn, run_id, "endpoint:11") == "not found in the retrieved pages"
    # every page read, and no result: not reported
    _result, judgement, run_id = check(conn, Reader({"participants": FACTS["participants"]}), trial, SET)
    assert judgement.label == "not full"
    assert rule_of(conn, run_id, "endpoint:11") == "not found in the whole document"


def test_the_next_part_is_told_what_was_found_so_far(conn):
    first_half = "Pain score at week twelve, group A: mean 3.1"
    report = readable([first_half, "Listing one", "Listing two", "Listing three", "Group B: mean 4.6"])
    trial = seed_documents(conn, {SUMMARY: readable(["A summary without results"]), REPORT: report})
    client = Reader({"D2:11": [(first_half, "partial_result")]})
    _result, _judgement, run_id = check(conn, client, trial, ANNEX)
    told = client.requests[-1]["messages"][0]["content"]
    assert f'Found on other pages so far: partial_result: "{first_half}" (page 1 of "Document 45").' in told
    assert "one part of longer documents" in told
    # the first call reads the summary alone and is told nothing of parts
    assert "one part of longer documents" not in client.requests[0]["messages"][0]["content"]
    assert rule_of(conn, run_id, "D2:11") == "verified partial_result, found only in a study report"


def test_a_part_the_model_skips_a_question_in_does_not_prove_it_missing(conn):
    class Forgetful(Reader):
        def read(self, request):
            answers = super().read(request)
            if len(self.requests) == 3:
                return [given for given in answers if given["key"] != "endpoint:11"]
            return answers

    trial = seed_documents(conn, {REPORT: LONG_REPORT})
    _result, judgement, run_id = check(conn, Forgetful({"participants": FACTS["participants"]}), trial, SET)
    assert judgement.label == "undecided"
    assert rule_of(conn, run_id, "endpoint:11") == "the model doesn't know"


def test_a_part_that_fails_fails_the_trial_when_nothing_else_answers(conn):
    trial = seed_documents(conn, {REPORT: LONG_REPORT})
    result, judgement, _run_id = check(conn, Reader(FACTS, fail_at=2), trial, SET)
    assert result.error == "widening: InternalServerError: overloaded" and judgement.label is None
    result, _judgement, _run_id = check(conn, Reader({}, fail_at=1), trial, ANNEX)
    assert result.error == "documents read last: InternalServerError: overloaded"


# --- study reports, read last ------------------------------------------------------------------------

DECLARATION = "The sponsor declares that this information is accurate"
SHORT_SUMMARY = readable(["Summary of results", "Overall 24 participants were randomised."])
WITH_DECLARATION = [*LONG_REPORT, *readable([DECLARATION])]


def test_a_study_report_is_read_for_what_the_summary_lacks_and_says_so(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    client = Reader(
        {
            "B1:recruited": FACTS["participants"],
            "D2:11": FACTS["endpoint:11"],
            "F4": [(DECLARATION, "other")],
        }
    )
    _result, judgement, run_id = check(conn, client, trial, ANNEX)
    # the summary is read first, alone
    first = client.requests[0]["messages"][0]["content"]
    assert "Document 1: Document 103 (results-summary)" in first and "study-report" not in first
    # then the report, numbered after it, for the questions the summary does not answer
    second = client.requests[1]["messages"][0]["content"]
    assert "Document 2: Document 45 (study-report)" in second and "results-summary" not in second
    assert "B1:recruited" not in asked_in(client.requests[1]) and "F4" in asked_in(client.requests[1])
    assert judgement.parts["F4"] == "reported"
    assert rule_of(conn, run_id, "F4") == "verified quote, found only in a study report"
    assert rule_of(conn, run_id, "B1:recruited") == "verified quote with a count"
    # what neither has is missing: the summary was read whole
    assert judgement.parts["F3"] == "missing" and rule_of(conn, run_id, "F3") == "not found in the whole document"
    # the report's version is one of the inputs: a new version makes the judgement outdated
    versions = conn.execute("SELECT document_versions FROM checks.judgement WHERE run_id = %s", (run_id,)).fetchone()[0]
    assert len(versions) == 2


def test_what_the_summary_lacks_stays_missing_when_the_report_is_not_read_whole(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: LONG_REPORT})
    _result, judgement, run_id = check(conn, Reader({}), trial, ANNEX, pages_in_parts=2)
    assert steps(conn, run_id, "parts")[0]["pages_read"] == 2
    assert (judgement.label, judgement.parts["F4"]) == ("incomplete", "missing")


def test_a_trial_with_only_a_study_report_is_judged_on_it(conn):
    trial = seed_documents(conn, {REPORT: WITH_DECLARATION})
    client = Reader({"F4": [(DECLARATION, "other")]})
    _result, judgement, run_id = check(conn, client, trial, ANNEX)
    assert judgement.parts["F4"] == "reported" and judgement.parts["F3"] == "missing"
    assert rule_of(conn, run_id, "F4") == "verified quote, found only in a study report"
    # read in part, what is not found is undecided
    _result, judgement, _run_id = check(conn, Reader({}), trial, ANNEX, pages_in_parts=2)
    assert judgement.label == "undecided"


def test_a_summary_nobody_could_read_yet_is_never_missing_anything(conn):
    trial = seed_documents(conn, {SUMMARY: [], REPORT: WITH_DECLARATION})
    summary = conn.execute("SELECT file_sha256 FROM core.document_current WHERE kind = 'results-summary'").fetchone()
    conn.execute("UPDATE core.file SET pages_extracted_at = NULL WHERE sha256 = %s", summary)
    _result, judgement, _run_id = check(conn, Reader({"F4": [(DECLARATION, "other")]}), trial, ANNEX)
    # the whole report was read, but what it lacks may be in the summary
    assert (judgement.parts["F4"], judgement.parts["F3"]) == ("reported", "undecided")


def test_what_the_readable_documents_lack_is_missing_when_another_cannot_be_read(conn):
    trial = seed_documents(conn, {SUMMARY: None, REPORT: WITH_DECLARATION})
    result, judgement, run_id = check(conn, Reader({"F4": [(DECLARATION, "other")]}), trial, ANNEX)
    assert (judgement.parts["F4"], judgement.parts["F3"]) == ("reported", "missing")
    assert judgement.unread is None  # it was read, but for one document, which the trace names
    assert steps(conn, run_id, "pages")[0]["documents_unreadable"] == ["Document 103"]
    assert len(result.document_versions) == 2


def test_a_refused_study_report_leaves_the_summary_to_judge_on(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    client = Reader({"B1:recruited": FACTS["participants"]}, refuse_from=2)
    _result, judgement, _run_id = check(conn, client, trial, ANNEX)
    assert (judgement.error, judgement.unread) == (None, None)
    assert judgement.parts["F4"] == "missing" and judgement.parts["B1"] != "missing"


def test_a_failed_part_never_makes_an_answer_missing(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    settings = small_settings({**IN_PARTS, "requirements": "annex-iv"})
    failing = Reader({"F4": [(DECLARATION, "other")]}, fail_at=3)
    failed = ev.run(conn, failing, [trial], settings, PROMPT, reuse=True)
    assert list(failed.failed.values()) == ["documents read last: InternalServerError: overloaded"]
    assert steps(conn, failed.run_id, "parts")[0]["error"] == "InternalServerError: overloaded"
    # the next refresh asks what failed, and the parts after it; what was answered is not asked again
    again = Reader({"F4": [(DECLARATION, "other")]})
    summary = ev.run(conn, again, [trial], settings, PROMPT, reuse=True)
    assert summary.labels == {"incomplete": 1}
    assert again.requests[0]["messages"] == failing.requests[2]["messages"]
    assert checks_db.judgements(conn, summary.run_id)[trial].parts["F4"] == "reported"


NOT_STARTED = "Part 2 of the study was never started"
LATE_RESULT = readable(["Title page", NOT_STARTED, "Listing one", "Listing two", "Listing three", RESULT])


def test_a_result_in_a_later_part_wins_over_words_that_there_is_none(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: LATE_RESULT})
    not_started = Reader({"D2:11": [(NOT_STARTED, "not_conducted")]})
    _result, judgement, run_id = check(conn, not_started, trial, ANNEX)
    # nothing else in the report: the end point is left out
    assert rule_of(conn, run_id, "D2:11") == "verified not_conducted: left out, found only in a study report"
    # the result comes last, so it is found only when the end point is still asked about then
    both = Reader({"D2:11": [(NOT_STARTED, "not_conducted"), (RESULT, "numeric_result")]})
    _result, _judgement, run_id = check(conn, both, trial, ANNEX)
    assert rule_of(conn, run_id, "D2:11") == "verified numeric result, found only in a study report"


def test_a_partial_result_in_the_summary_is_not_left_out_for_words_in_the_report(conn):
    half = "Pain score at week twelve, group A: mean 3.1"
    trial = seed_documents(conn, {SUMMARY: readable([half]), REPORT: LATE_RESULT})
    client = Reader({"D2:11": [(half, "partial_result"), (NOT_STARTED, "not_conducted")]})
    _result, judgement, run_id = check(conn, client, trial, ANNEX)
    assert rule_of(conn, run_id, "D2:11") == "verified partial_result" and judgement.parts["D2"] == "partly reported"
    # every later part is told both passages, so the halves of an answer can be put together
    told = client.requests[-1]["messages"][0]["content"]
    assert f'partial_result: "{half}"' in told and f'not_conducted: "{NOT_STARTED}"' in told


def test_what_a_trial_may_not_have_is_looked_for_in_the_report_too(conn):
    run_in = "A run-in period of two weeks came before randomisation"
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: [*LONG_REPORT, *readable([run_in])]})
    _result, judgement, run_id = check(conn, Reader({"B2": [(run_in, "other")]}), trial, ANNEX)
    assert judgement.parts["B2"] == "reported"
    assert rule_of(conn, run_id, "B2") == "verified quote, found only in a study report"
    # neither has it: it does not apply to this trial
    _result, judgement, _run_id = check(conn, Reader({}), trial, ANNEX)
    assert judgement.parts["B2"] == "not applicable"


def test_reviewers_who_read_summaries_are_compared_with_what_the_summary_says(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: LONG_REPORT})
    client = Reader({"B1:recruited": FACTS["participants"], "D2:11": FACTS["endpoint:11"]})
    _result, judgement, run_id = check(conn, client, trial, ANNEX)
    rules = steps(conn, run_id, "rules")[0]["trace"]
    assert (rules["D2:11"]["answer"], rules["D2:11"]["first_answer"]) == ("reported", "missing")
    assert "first_answer" not in rules["B1:recruited"]
    ours = readings.read(readings.load("eu-ctr-results"), judgement.label, rules)
    assert (ours.parts["participants"], ours.parts["outcomes"], ours.label) == (True, False, "not full")


def test_whole_files_sends_the_summary_and_reads_the_report_by_its_text(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    settings = small_settings({**IN_PARTS, "requirements": "annex-iv", "method": "files"})
    client = Reader({"F4": [(DECLARATION, "other")]})
    run_id = start(conn, ANNEX)
    result = ev.check_trial(conn, client, run_id, trial, settings, PROMPT, ANNEX)
    files = [block for block in client.requests[0]["messages"][0]["content"] if block["type"] == "document"]
    assert [file["title"] for file in files] == ["Document 1: Document 103"]
    assert "Document 2: Document 45 (study-report)" in client.requests[1]["messages"][0]["content"]
    assert result.error is None and rule_of(conn, run_id, "F4") == "verified quote, found only in a study report"


def test_whole_files_reads_a_report_without_a_summary_by_its_text(conn):
    trial = seed_documents(conn, {REPORT: WITH_DECLARATION})
    settings = small_settings({**IN_PARTS, "requirements": "annex-iv", "method": "files"})
    client = Reader({"F4": [(DECLARATION, "other")]})
    result = ev.check_trial(conn, client, start(conn, ANNEX), trial, settings, PROMPT, ANNEX)
    assert result.error is None and isinstance(client.requests[0]["messages"][0]["content"], str)


def test_a_part_whose_answer_was_cut_off_is_asked_again_with_twice_the_room(conn):
    trial = seed_documents(conn, {REPORT: WITH_DECLARATION})
    client = Reader({"F4": [(DECLARATION, "other")]}, cut_off_at=1)
    result, judgement, run_id = check(conn, client, trial, ANNEX)
    assert result.error is None and judgement.parts["F4"] == "reported"
    first, longer = client.requests[:2]
    assert longer["max_tokens"] == 2 * first["max_tokens"] and longer["messages"] == first["messages"]
    # the calls of the parts are numbered after the ones with a fixed number
    calls = [step["call"] for step in steps(conn, run_id, "call")]
    assert calls == list(range(ev.LONGER_CALL + 1, ev.LONGER_CALL + 1 + len(client.requests)))


def test_nothing_is_read_last_when_the_summary_has_it_all(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    everything = {}
    for question in ev.preview_trial(conn, trial, ANNEX)[0]:
        everything[question.key] = FACTS["participants"]
    client = Reader(everything)
    _result, judgement, _run_id = check(conn, client, trial, ANNEX)
    assert judgement.label == "complete" and len(client.requests) == 1


def test_each_part_is_a_round_of_its_own_in_batches(conn):
    trial = seed_documents(conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    settings = small_settings({**IN_PARTS, "requirements": "annex-iv"})
    direct = Reader({"F4": [(DECLARATION, "other")]})
    check(conn, direct, trial, ANNEX)
    client = BatchReader({"F4": [(DECLARATION, "other")]})
    summary = ev.run_batched(conn, client, [trial], settings, {}, PROMPT, foreground=True)
    assert summary.labels == {"incomplete": 1}
    assert len(client.batches.sent) == len(direct.requests) > 2
    # and the same requests, one after the other
    assert [sent["requests"][0]["params"]["messages"] for sent in client.batches.sent] == [
        request["messages"] for request in direct.requests
    ]


class BatchReader(Reader):
    """The reader, asked in batches: each request is answered when it is sent."""

    def __init__(self, passages):
        super().__init__(passages)
        self.replies = SimpleNamespace(pop=self.next_reply)

    def next_reply(self, _position):
        return self.read(self.requests[-1])


# --- the pages ---------------------------------------------------------------------------------------


def test_the_trial_page_says_what_only_the_study_report_has(app_conn, admin_client):
    trial = seed_documents(app_conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    _result, _judgement, run_id = check(app_conn, Reader({"F4": [(DECLARATION, "other")]}), trial, ANNEX)
    page = admin_client.get(f"/trials/{trial}?run={run_id}").text
    assert "What the summary lacks was looked for in the study report too" in page
    assert "From the study report, not from the summary: Does the sponsor declare" in page
    assert "(from the study report)" in page
    assert "Long documents, read part by part" in page and "9 of 9 pages in" in page
    assert overview.trial_judgements(app_conn, trial)[0].label == "incomplete"
    assert "for what those lack: <code>study-report</code>" in admin_client.get("/requirements").text


def test_the_trial_page_does_not_say_that_a_report_without_text_was_searched(app_conn, admin_client):
    # a scan: pages without letters
    trial = seed_documents(app_conn, {SUMMARY: SHORT_SUMMARY, REPORT: ["", ""]})
    client = Reader({})
    _result, _judgement, run_id = check(app_conn, client, trial, ANNEX)
    assert len(client.requests) == 1
    page = admin_client.get(f"/trials/{trial}?run={run_id}").text
    assert "This is what the summary of this trial has" in page
    assert "What the summary lacks was looked for" not in page


def test_the_trial_page_says_when_there_is_only_a_study_report(app_conn, admin_client):
    trial = seed_documents(app_conn, {REPORT: WITH_DECLARATION})
    assert "Not checked yet." in admin_client.get(f"/trials/{trial}").text
    check(app_conn, Reader({"F4": [(DECLARATION, "other")]}), trial, ANNEX)
    page = admin_client.get(f"/trials/{trial}").text
    assert "trial has no summary, so this is what its study report has" in page
    # it says so once, not at every answer
    assert "from the study report" not in page.lower()
    assert "What the summary lacks" not in page


# --- the set -----------------------------------------------------------------------------------------


def test_the_24_items_read_the_summary_first_and_study_reports_last():
    assert (ANNEX.read_first, ANNEX.read_last) == (("results-summary",), ("study-report",))
    assert SET.read_last == () and SET.read_first == SET.document_kinds


def test_a_set_reads_last_only_kinds_it_reads_and_something_before():
    data = {
        "name": "x",
        "document_kinds": ["results-summary"],
        "read_last": ["study-report"],
        "parts": {"A": {}},
        "labels": [{"name": "undecided", "means": "open"}],
        "requirements": [],
    }
    with pytest.raises(ValueError, match="not one of its document_kinds"):
        requirements._check_set("x", data, [])
    with pytest.raises(ValueError, match="nothing is read first"):
        requirements._check_set("x", {**data, "read_last": ["results-summary"]}, [])

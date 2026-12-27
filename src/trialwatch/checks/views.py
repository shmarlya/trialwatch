"""How the trial page shows a check's trace (ADR-004): the steps' titles, each model call laid out
for reading, and the files the steps name; and how it shows the 24 items of Annex IV."""

import json
from dataclasses import dataclass

from trialwatch.checks.requirements import (
    FROM_PICTURE,
    MISSING,
    PARTLY_REPORTED,
    REPORTED,
    UNDECIDED,
    RequirementSet,
    only_in,
)
from trialwatch.db import overview

# Names of the trace steps as the trial page shows them
STEP_TITLES = {
    "questions": "Questions: the requirements for this trial",
    "pages": "Documents and pages read",
    "retrieval": "Retrieval: what the model is shown",
    "call": "Model call",
    "widening": "Widening",
    "parts": "Long documents, read part by part",
    "second_try": "Second try, with the PDF pages",
    "verification": "Quote verification",
    "rules": "Rules",
    "error": "Stopped",
}


def files_by_hex(steps: list[overview.StepRow]) -> dict[str, dict]:
    """File hash (hex) -> {doc, title} from the trace's pages step, to name files in other steps."""
    files = {}
    for step in steps:
        if step.name != "pages":
            continue
        for document in step.data.get("documents", []):
            files[document["file"]] = document
    return files


@dataclass
class CallView:
    """One model call of a trace, laid out for reading: what was sent and what came back."""

    number: int
    asked: list[dict]
    message: str | None
    schema: str | None
    settings: dict
    answer_text: str
    answers: list[dict]
    answer_error: str | None


def call_view(data: dict) -> CallView:
    """The call step's stored data as the trial page shows it. Runs before the request was stored
    have no message or schema."""
    request = data.get("request") or {}
    message = None
    messages = request.get("messages")
    if isinstance(messages, list) and messages:
        content = messages[0].get("content")
        if isinstance(content, str):
            message = content
        elif isinstance(content, list):
            # the files method: attached files (stored by their sha256), then the text
            pieces = []
            for block in content:
                if block.get("type") == "document":
                    source = block.get("source") or {}
                    pages = ""
                    if source.get("pages"):
                        pages = f" · its pages {', '.join(str(page_no) for page_no in source['pages'])}"
                    pieces.append(
                        f"[attached file] {block.get('title')} · sha256 {str(source.get('sha256', ''))[:12]} · "
                        f"{source.get('bytes', '?')} bytes{pages}"
                    )
                elif block.get("type") == "text":
                    pieces.append(block.get("text", ""))
            message = "\n\n".join(pieces)
    schema = None
    output_config = request.get("output_config") or {}
    output_format = output_config.get("format") or {}
    if output_format.get("schema"):
        schema = json.dumps(output_format["schema"], indent=2, ensure_ascii=False)
    settings = {}
    for name in ("model", "max_tokens", "thinking", "betas", "fallbacks"):
        if name in request:
            settings[name] = request[name]
    if "effort" in output_config:
        settings["effort"] = output_config["effort"]
    raw = data.get("answer") or ""
    answer_text = raw
    answers = []
    answer_error = None
    try:
        parsed = json.loads(raw)
        answer_text = json.dumps(parsed, indent=2, ensure_ascii=False)
        for answer in parsed.get("answers", []):
            answers.append(answer)
    except (ValueError, AttributeError) as exc:
        if raw:
            answer_error = f"not valid JSON: {exc}"
    asked = data.get("asked")
    if not asked:
        asked = []
        for key in data.get("questions", []):
            asked.append({"key": key, "text": ""})
    return CallView(data.get("call", 0), asked, message, schema, settings, answer_text, answers, answer_error)


def has_only(kind: str, steps: list[overview.StepRow]) -> bool:
    """Whether every document a judgement was made on is of this kind, from its trace. Not when the text of
    another one was not extracted yet: the trace doesn't say of what kind that is."""
    kinds = set()
    for step in steps:
        if step.name != "pages":
            continue
        if step.data.get("documents_without_text"):
            return False
        for document in step.data["documents"]:
            kinds.add(document["kind"])
    return kinds == {kind}


def kinds_read_in_parts(steps: list[overview.StepRow]) -> set[str]:
    """The kinds of documents a judgement really read part by part, such as study reports: not one that is a
    scan without text, nor one it had no question left for."""
    kinds = set()
    for step in steps:
        if step.name == "parts":
            kinds.update(step.data.get("kinds", []))
    return kinds


# --- the 24 items of Annex IV ---------------------------------------------------------------------


@dataclass(frozen=True)
class FactView:
    """One question of an item, with what it came to and the evidence for it."""

    text: str
    # one of requirements.ITEM_ANSWERS; None for a run made before runs recorded it
    answer: str | None
    rule: str
    evidence: overview.QuestionRow | None

    @property
    def from_picture(self) -> bool:
        """Whether its quote was read from the page's picture, because the page's text lacks it."""
        return self.rule.endswith(FROM_PICTURE)

    @property
    def only_in(self) -> str | None:
        """The kind of document that alone has it ("study report"); None when the results summary does."""
        return only_in(self.rule)


@dataclass(frozen=True)
class ItemView:
    """One item of a trial: its answer, the questions that keep it from being reported, and all of them."""

    code: str
    title: str
    answer: str
    lacking: list[FactView]
    facts: list[FactView]

    @property
    def only_elsewhere(self) -> list[FactView]:
        """The questions answered in full, but not by the results summary."""
        return [fact for fact in self.facts if fact.only_in is not None and fact.answer == REPORTED]


def item_views(
    requirement_set: RequirementSet,
    judgement: overview.JudgementRow,
    asked: list[dict],
    evidence: list[overview.QuestionRow],
) -> list[ItemView]:
    """A judgement against a set whose parts are items, item by item. `asked`: the questions of its run's
    trace, whose texts name the trial's own end points."""
    by_key = {row.key: row for row in evidence}
    facts_by_item: dict[str, list[FactView]] = {}
    for question in asked:
        settled = {}
        if judgement.trace is not None and question["key"] in judgement.trace:
            settled = judgement.trace[question["key"]]
        fact = FactView(question["text"], settled.get("answer"), settled.get("rule", ""), by_key.get(question["key"]))
        if question["part"] not in facts_by_item:
            facts_by_item[question["part"]] = []
        facts_by_item[question["part"]].append(fact)
    views = []
    for code, answer in judgement.parts.items():
        title = requirement_set.parts.get(code, {}).get("title", code)
        facts = facts_by_item.get(code, [])
        lacking = [fact for fact in facts if fact.answer in (MISSING, PARTLY_REPORTED)]
        views.append(ItemView(code, title, answer, lacking, facts))
    return views


@dataclass(frozen=True)
class ItemsReported:
    """How many of a trial's items came to what. Those that don't apply are in none."""

    reported: int
    # the items with a decided answer: reported, partly reported or missing
    settled: int
    undecided: int

    @property
    def share(self) -> float | None:
        """The share of the settled items reported in full, 0 to 100, as the reports count it
        (checks.items_reported)."""
        if self.settled == 0:
            return None
        return 100 * self.reported / self.settled


def items_reported(parts: dict) -> ItemsReported:
    """What a trial's summary reports, from its judgement's parts (item -> its answer)."""
    answers = list(parts.values())
    reported = answers.count(REPORTED)
    settled = reported + answers.count(PARTLY_REPORTED) + answers.count(MISSING)
    return ItemsReported(reported, settled, answers.count(UNDECIDED))

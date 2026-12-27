"""Scoring one check run against a gold dataset (gold/compare.py; ADR-001, ADR-003): part by part and
per trial, with false accusations, missed trials, and trials set aside because our check read a
document posted on or after the day the reviewers read theirs."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from calls import recorded_call
from test_evidence import ANNEX, SET, start_a_run

from trialwatch.db import checks as checks_db
from trialwatch.db import core
from trialwatch.db.core import Identifier
from trialwatch.gold import compare, datasets

REPO_GOLD = Path(__file__).parent.parent / "data" / "gold"
# What the reviewers wrote down
FULL = {"participants": True, "outcomes": True, "cancelled": False}
NOT_FULL = {"participants": True, "outcomes": False, "cancelled": False}
# What our check answered on what they looked at: the number of participants and the primary end point
REPORTED = {"B1:recruited": "reported", "D2:7": "reported"}
NO_RESULT = {"B1:recruited": "reported", "D2:7": "missing"}
UNDECIDED = {"B1:recruited": "reported", "D2:7": "undecided"}
RULES = {"reported": (True, "verified quote with a count"), "missing": (False, "not found"),
         "undecided": (None, "no answer")}
# The reviewers read their documents on this day
AS_OF = "2025-11-10"
BEFORE = datetime(2025, 11, 9, 23, 59, 59, tzinfo=UTC)
ON_THE_DAY = datetime(2025, 11, 10, 0, 0, tzinfo=UTC)
# Items, by what happens to them
ACCUSED = "1999-000000-10-01"
MISSED = "1999-000000-10-02"
AGREED = "1999-000000-10-03"
LEFT_OPEN = "1999-000000-10-04"
LATER_DOCUMENT = "1999-000000-10-05"
FAILED = "1999-000000-10-06"
NO_LABEL = "1999-000000-10-07"
NOT_HERE = "1999-000000-10-08"


def an_item(key, label, parts=None, comment=None):
    expected = FULL
    if parts is not None:
        expected = parts
    return datasets.Item(key=key, identifiers=[Identifier("eu-ct", key)], title=f"Trial {key}",
                         expected_parts=dict(expected), expected_label=label, reviews=[], reviewers_agreed=True,
                         comment=comment, evidence=[], details={})


def a_dataset(items, requirements="eu-ctr-results"):
    return datasets.Dataset(name="test", version="v1", title="Test", description="For tests", citation=None, url=None,
                            requirements=requirements, parts=["participants", "outcomes", "cancelled"],
                            labels=["full", "not full"], evidence={"document_kinds": ["results-summary"], "as_of": AS_OF},
                            built_from=[], built_with="tests", items=items)


ITEMS = [
    an_item(ACCUSED, "full", comment="every outcome is in table 3"),
    an_item(MISSED, "not full", parts=NOT_FULL),
    an_item(AGREED, "full"),
    an_item(LEFT_OPEN, "full"),
    an_item(LATER_DOCUMENT, "full"),
    an_item(FAILED, "full"),
    an_item(NO_LABEL, None),
    an_item(NOT_HERE, "full"),
]


def a_trial(conn, ct_number, published_at):
    """A trial with one results summary, posted when its source says; returns (trial, document version)."""
    saved = core.save_trial_record(conn, source="ctis", source_key=ct_number, identifiers=[Identifier("eu-ct", ct_number)],
                                   payload={"ctNumber": ct_number}, registered={},
                                   content_hash=hashlib.sha256(ct_number.encode()).digest())
    content = f"%PDF-1.7 results of {ct_number}".encode()
    stored = core.save_document_version(conn, source="ctis", source_key=f"results-{ct_number}", kind="results-summary",
                                        title="Results", language=None, version="1", content=content,
                                        media_type="application/pdf", sha256=hashlib.sha256(content).digest(),
                                        published_at=published_at)
    row = conn.execute("SELECT id FROM core.document_version WHERE document_id = %s", (stored.document_id,)).fetchone()
    return saved.trial_id, row[0]


def judge(conn, run_id, ct_number, answers, published_at=BEFORE, error=None):
    """The run's judgement of the trial with these answers. It is always incomplete: something the reviewers
    didn't look at is missing."""
    trial_id, version_id = a_trial(conn, ct_number, published_at)
    label = "incomplete"
    if error is not None:
        label = None
    checks_db.save_judgement(conn, run_id, trial_id, parts={"F4": "missing"}, label=label, served_by=[],
                             record_id=None, document_versions=[version_id], duration_ms=5, error=error)
    trace = {"F4": {"value": False, "rule": "not found", "answer": "missing"}}
    for key, said in answers.items():
        value, rule = RULES[said]
        trace[key] = {"value": value, "rule": rule, "answer": said}
    checks_db.save_steps(conn, run_id, trial_id, [{"name": "rules", "at": BEFORE, "data": {"trace": trace}}])
    recorded_call(conn, run_id, trial_id, input_tokens=100, output_tokens=10, cost_usd="0")


def a_judged_run(conn):
    """A finished run that judged every item's trial but NOT_HERE's (not in the database)."""
    core.act_as(conn, "test-person")
    run_id = start_a_run(conn, ANNEX)
    judge(conn, run_id, ACCUSED, NO_RESULT)
    judge(conn, run_id, MISSED, REPORTED)
    judge(conn, run_id, AGREED, REPORTED)
    judge(conn, run_id, LEFT_OPEN, UNDECIDED)
    judge(conn, run_id, LATER_DOCUMENT, NO_RESULT, published_at=ON_THE_DAY)
    judge(conn, run_id, FAILED, {}, error="InternalServerError: overloaded")
    judge(conn, run_id, NO_LABEL, REPORTED)
    checks_db.finish_run(conn, run_id, status="failed", error=None, trials=7, errors=1)
    return run_id


def test_a_run_is_scored_part_by_part_and_per_trial(conn):
    run_id = a_judged_run(conn)
    scored = compare.compare_run(conn, run_id, a_dataset(ITEMS))
    assert (scored.dataset, scored.run_id, scored.model, scored.prompt, scored.requirements) == (
        "test/v1", run_id, "claude-test", "evidence", "annex-iv")
    # items with a label: compared, not judged in the run, failed, or set aside
    assert (scored.labelled, scored.compared) == (7, 4)
    assert scored.not_in_run == [NOT_HERE]
    assert scored.errors == {FAILED: "InternalServerError: overloaded"}
    # our check read a document posted on the reviewers' day: it may not be the one they read
    assert scored.set_aside == [LATER_DOCUMENT]
    assert scored.parts == {"participants": [4, 4], "outcomes": [3, 1], "cancelled": [4, 4]}
    assert scored.parts_open == {"participants": 0, "outcomes": 1, "cancelled": 0}
    assert scored.labels == {("not full", "full"): 1, ("full", "not full"): 1, ("full", "full"): 1,
                             ("undecided", "full"): 1}
    # the costliest error: ours "not full" where theirs is "full"
    assert scored.false_accusations == [ACCUSED]
    assert scored.missed == [MISSED]
    disagreed = []
    for disagreement in scored.disagreements:
        disagreed.append((disagreement.key, disagreement.ours, disagreement.theirs, disagreement.comment))
    assert disagreed == [(ACCUSED, "not full", "full", "every outcome is in table 3"), (MISSED, "full", "not full", None)]
    # the tokens of every judgement of a labelled item
    assert (scored.input_tokens, scored.output_tokens) == (600, 60)


def test_the_score_reads_as_lines(conn):
    run_id = a_judged_run(conn)
    scored = compare.compare_run(conn, run_id, a_dataset(ITEMS))
    lines = compare.report_lines(scored)
    assert lines[0] == (f"run {run_id} against test/v1 · model claude-test, effort low, prompt evidence, "
                        "requirements annex-iv")
    assert lines[1] == ("items with a label 7: compared 4, not judged in the run 1, errors 1, set aside (we read "
                        "documents posted after the reviewers' day) 1")
    assert lines[2:5] == ["  participants  4/4 agree with the reviewers, 0 left open",
                          "  outcomes      1/3 agree with the reviewers, 1 left open",
                          "  cancelled     4/4 agree with the reviewers, 0 left open"]
    assert lines[5:9] == ["  ours full      · theirs full     1", "  ours full      · theirs not full 1",
                          "  ours not full  · theirs full     1", "  ours undecided · theirs full     1"]
    assert lines[9:] == ["false accusations (ours not full, theirs full): 1 (1 clear, 0 contested: a reviewer read it "
                         "as we did); missed (ours full, theirs not full): 1",
                         "decided items that agree with the final label or with at least one reviewer: 1",
                         "tokens in 600, out 60; cost $0.00"]
    disagreements = compare.disagreement_lines(scored)
    assert len(disagreements) == 3
    assert disagreements[0].startswith(f"  {ACCUSED} ours not full (") and "outcomes=0" in disagreements[0]
    assert disagreements[0].endswith("theirs full (participants=1 outcomes=1 cancelled=0) [clear false accusation]: "
                                     "every outcome is in table 3")
    assert disagreements[1].endswith("theirs not full (participants=1 outcomes=0 cancelled=0): ")
    assert disagreements[2] == f"  {FAILED}: InternalServerError: overloaded"


def a_review(name, parts):
    return datasets.Review(reviewer=name, parts=dict(parts), asked_to_check=None, comment=None)


def test_a_false_accusation_a_reviewer_also_read_is_contested(conn):
    """ACCUSED: one of its reviewers read an outcome as not reported, as we did; MISSED: one reviewer
    cleared it, as we did, so ours agrees with a reviewer though not with the final label."""
    run_id = a_judged_run(conn)
    items = list(ITEMS)
    items[0] = datasets.Item(**{**ITEMS[0].__dict__, "reviews": [a_review("first", FULL), a_review("second", NOT_FULL)]})
    items[1] = datasets.Item(**{**ITEMS[1].__dict__, "reviews": [a_review("first", FULL), a_review("second", NOT_FULL)]})
    scored = compare.compare_run(conn, run_id, a_dataset(items))
    assert scored.false_accusations == [ACCUSED] and scored.contested_accusations == [ACCUSED]
    assert scored.disagreements[0].tier == "contested" and scored.disagreements[1].tier is None
    # AGREED, and MISSED through its first reviewer; ACCUSED's "not full" matches its second reviewer too
    assert scored.agrees_with_a_reviewer == 3
    assert scored.item_labels[LEFT_OPEN] == "undecided" and scored.expected_labels[LEFT_OPEN] == "full"


def test_the_items_ours_leaves_open_or_disagrees_on_show_each_answer_and_its_rule(conn):
    run_id = a_judged_run(conn)
    trial_id = compare.trial_of_item(conn, an_item(LEFT_OPEN, "full"))
    answer = checks_db.Answer(found=True, kind="numeric_result", quote="A total of 23   participants were enrolled",
                              document_version_id=None, file_sha256=None, page_no=3, note="the count", verified=True)
    checks_db.save_answer(conn, run_id, trial_id, "B1:recruited", None, [], False, answer)
    checks_db.save_answer(conn, run_id, trial_id, "D2:7", "Overall survival", [], True, None)
    # an answer the reviewers' questions don't need is not listed
    checks_db.save_answer(conn, run_id, trial_id, "F4", None, [], True, None)
    scored = compare.compare_run(conn, run_id, a_dataset(ITEMS))
    assert scored.undecided == [LEFT_OPEN]
    assert compare.undecided_lines(scored) == [
        f"  {LEFT_OPEN} theirs full",
        "      B1:recruited: yes · verified quote with a count · found, numeric_result, p.3",
        "        “A total of 23 participants were enrolled”",
        "        note: the count",
        "      D2:7: undecided · no answer · no answer, asked again with every page",
    ]
    # an item disagreed on whose trial has no answers stored shows no lines under it
    assert scored.details[ACCUSED] == []


def test_a_run_is_only_scored_against_labels_its_answers_can_be_read_as(conn):
    core.act_as(conn, "test-person")
    other_run = start_a_run(conn, SET)
    with pytest.raises(ValueError, match="judged against three-questions, but test/v1 is compared with judgements "
                                         "against annex-iv"):
        compare.compare_run(conn, other_run, a_dataset(ITEMS))
    with pytest.raises(FileNotFoundError, match="no reading 'another-set'"):
        compare.compare_run(conn, other_run, a_dataset(ITEMS, requirements="another-set"))
    with pytest.raises(ValueError, match="no check run 987654321"):
        compare.compare_run(conn, 987654321, a_dataset(ITEMS))


def test_without_a_reading_day_nothing_is_set_aside(conn):
    run_id = a_judged_run(conn)
    dataset = a_dataset(ITEMS)
    dataset.evidence["as_of"] = None
    scored = compare.compare_run(conn, run_id, dataset)
    assert scored.set_aside == [] and scored.compared == 5
    assert compare.evidence_day(a_dataset(ITEMS)).isoformat() == AS_OF


def meta(version, requirements="eu-ctr-results"):
    return {"name": "test", "version": version, "title": "Test", "description": "For tests", "citation": None,
            "url": None, "requirements": requirements, "parts": ["participants", "outcomes", "cancelled"],
            "labels": ["full", "not full"], "evidence": {"document_kinds": [], "as_of": None, "description": ""},
            "built_from": [], "built_with": "tests", "items": 1}


def test_a_run_is_scored_by_default_against_the_newest_dataset_of_its_requirement_set(conn, tmp_path, monkeypatch):
    core.act_as(conn, "test-person")
    run_id = start_a_run(conn, ANNEX)
    assert compare.dataset_for_run(conn, run_id) == "bruckner/2026-03-16"
    monkeypatch.setenv("TRIALWATCH_GOLD_DIR", str(tmp_path))
    assert compare.dataset_for_run(conn, run_id) is None
    datasets.write_version(tmp_path, meta("v1"), [an_item(AGREED, "full")])
    datasets.write_version(tmp_path, meta("v2"), [an_item(AGREED, "full")])
    assert compare.dataset_for_run(conn, run_id) == "test/v2"
    # no dataset's reviewers answered what a check with other questions asks
    assert compare.dataset_for_run(conn, start_a_run(conn, SET)) is None
    assert compare.dataset_for_run(conn, 987654321) is None

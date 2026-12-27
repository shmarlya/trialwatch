"""The 24 items of Annex IV as a requirement set (checks/requirement_sets/annex-iv.json): which questions a
trial gets, and what each item comes to: reported, partly reported, missing, not applicable or undecided."""

import json

import pytest
from conftest import small_settings
from test_evidence import ANNEX, CT, SET, FakeClient, FolderOf, _evidence, answer, seed, start_a_run, write_set
from test_gold_evaluate import fake_workflow
from typer.testing import CliRunner

from trialwatch import cli
from trialwatch.checks import evidence as ev
from trialwatch.checks import requirements
from trialwatch.checks import settings as check_settings
from trialwatch.checks.prompts import load_prompt
from trialwatch.db import checks as checks_db

ITEMS = [
    "A1",
    "A2",
    "A3",
    "A4",
    "A5",
    "A6",
    "A7",
    "B1",
    "B2",
    "B3",
    "C1",
    "C2",
    "C3",
    "D1",
    "D2",
    "D3",
    "E1",
    "E2",
    "E3",
    "E4",
    "F1",
    "F2",
    "F3",
    "F4",
]
PRIMARY = [{"id": 11, "number": 1, "text": "Pain score at week 12"}]
SECONDARY = [{"id": 21, "number": 1, "text": "Sleep"}, {"id": 22, "number": 2, "text": "Quality of life"}]
WITH_SECONDARY = {"primary_endpoints": PRIMARY, "secondary_endpoints": SECONDARY}
WITHOUT_SECONDARY = {"primary_endpoints": PRIMARY, "secondary_endpoints": []}


def keys_of(questions):
    return [question.key for question in questions]


def everything_reported(questions):
    """A verified quote for every question, with a count of people in it."""
    evidence = {}
    for question in questions:
        evidence[question.key] = _evidence(question.key, quote="24 participants")
    return evidence


def judged_with(registered, changed):
    """The judgement of a trial that reports everything except what `changed` says, by question."""
    questions = requirements.questions_for(ANNEX, registered)
    evidence = everything_reported(questions)
    evidence.update(changed)
    judged, _trace = requirements.judge(ANNEX, questions, evidence)
    return judged


def not_found(key, whole=True):
    return _evidence(key, found=False, verified=False, whole=whole)


def judged_with_only(found):
    """The judgement of a trial whose document says nothing but what `found` says, by question."""
    evidence = {}
    for question in requirements.questions_for(ANNEX, WITH_SECONDARY):
        evidence[question.key] = not_found(question.key)
    evidence.update(found)
    judged, _trace = requirements.judge(ANNEX, requirements.questions_for(ANNEX, WITH_SECONDARY), evidence)
    return judged


def test_the_set_has_the_24_items_and_every_one_has_a_question_and_a_title():
    assert list(ANNEX.parts) == ITEMS
    keys = keys_of(requirements.questions_for(ANNEX, WITH_SECONDARY))
    assert len(keys) == len(set(keys))
    asked_about = {question.part for question in requirements.questions_for(ANNEX, WITH_SECONDARY)}
    assert asked_about == set(ITEMS)
    for part in ANNEX.parts.values():
        assert part["title"].endswith("?")
    for rule in ANNEX.labels[1:3]:
        assert list(rule.true + rule.false) == ITEMS


def test_every_registered_end_point_is_asked_about_primary_and_secondary():
    questions = requirements.questions_for(ANNEX, WITH_SECONDARY)
    about_end_points = [question for question in questions if question.item_text is not None]
    assert keys_of(about_end_points) == ["D2:11", "D3:21", "D3:22"]
    assert 'Registered secondary end point 2: "Quality of life"' in about_end_points[2].text


def test_a_trial_that_reports_everything_is_complete():
    judged = judged_with(WITH_SECONDARY, {})
    assert judged["label"] == "complete" and set(judged["parts"].values()) == {"reported"}


def test_a_trial_without_secondary_end_points_is_not_asked_about_them():
    keys = keys_of(requirements.questions_for(ANNEX, WITHOUT_SECONDARY))
    assert "D1:secondary" not in keys and "D1:primary" in keys
    judged = judged_with(WITHOUT_SECONDARY, {})
    assert judged["parts"]["D3"] == "not applicable" and judged["label"] == "complete"


def test_no_registered_primary_end_point_is_undecided_not_not_applicable():
    judged = judged_with({"primary_endpoints": [], "secondary_endpoints": []}, {})
    assert judged["parts"]["D2"] == "undecided" and judged["label"] == "undecided"


def test_what_a_trial_may_not_have_is_not_applicable_when_nothing_is_found():
    judged = judged_with(
        WITH_SECONDARY,
        {"B2": not_found("B2"), "C3": not_found("C3"), "A6:background_therapy": not_found("A6:background_therapy")},
    )
    assert judged["parts"]["B2"] == "not applicable" and judged["parts"]["C3"] == "not applicable"
    assert judged["parts"]["A6"] == "reported" and judged["label"] == "complete"
    # pages the model did not see may have it
    judged = judged_with(WITH_SECONDARY, {"B2": not_found("B2", whole=False)})
    assert judged["parts"]["B2"] == "undecided" and judged["label"] == "undecided"


def test_an_item_with_some_of_its_facts_is_partly_reported_and_the_trial_incomplete():
    judged = judged_with(WITH_SECONDARY, {"A5:analysis_date": not_found("A5:analysis_date")})
    assert judged["parts"]["A5"] == "partly reported" and judged["label"] == "incomplete"
    judged = judged_with(WITH_SECONDARY, {"D3:21": _evidence("D3:21", kind="narrative_only", quote="slept better")})
    assert judged["parts"]["D3"] == "partly reported"
    # numbers for all participants together where the item asks for each group
    judged = judged_with(WITH_SECONDARY, {"C2": _evidence("C2", kind="partial_result", quote="12 women, 12 men")})
    assert judged["parts"]["C2"] == "partly reported" and judged["label"] == "incomplete"


def test_an_item_with_none_of_its_facts_is_missing():
    judged = judged_with(
        WITH_SECONDARY,
        {"F4": not_found("F4"), "E1:method": not_found("E1:method"), "E1:period": not_found("E1:period")},
    )
    assert judged["parts"]["F4"] == "missing" and judged["parts"]["E1"] == "missing"
    assert judged["label"] == "incomplete"


def test_an_open_question_leaves_its_item_undecided_unless_another_fact_is_missing():
    unknown = _evidence("A5:stage", found=None, verified=False)
    judged = judged_with(WITH_SECONDARY, {"A5:stage": unknown})
    assert judged["parts"]["A5"] == "undecided" and judged["label"] == "undecided"
    judged = judged_with(WITH_SECONDARY, {"A5:stage": unknown, "A5:end_date": not_found("A5:end_date")})
    assert judged["parts"]["A5"] == "partly reported" and judged["label"] == "incomplete"


def test_an_end_point_whose_part_of_the_trial_never_started_is_left_out():
    never_started = _evidence("D3:22", kind="not_conducted", quote="No subjects entered Part B")
    judged = judged_with(WITH_SECONDARY, {"D3:22": never_started})
    assert judged["parts"]["D3"] == "reported" and judged["label"] == "complete"
    # the other end point still counts
    judged = judged_with(WITH_SECONDARY, {"D3:22": never_started, "D3:21": not_found("D3:21")})
    assert judged["parts"]["D3"] == "missing" and judged["label"] == "incomplete"
    # with none left, there is nothing the trial could report
    judged = judged_with(
        WITH_SECONDARY, {"D3:22": never_started, "D3:21": _evidence("D3:21", kind="not_conducted", quote="No Part A")}
    )
    assert judged["parts"]["D3"] == "not applicable" and judged["label"] == "complete"


def test_an_item_of_one_question_can_be_left_out_and_keeps_why():
    questions = requirements.questions_for(ANNEX, WITH_SECONDARY)
    evidence = everything_reported(questions)
    evidence["C1"] = _evidence("C1", kind="not_conducted", quote="Nobody took part")
    judged, trace = requirements.judge(ANNEX, questions, evidence)
    assert judged["parts"]["C1"] == "not applicable"
    assert trace["C1"] == {"value": None, "rule": "verified not_conducted: left out", "answer": "not applicable"}


def test_a_trial_in_which_nobody_took_part_gets_its_own_label():
    # 2022-500339-35-01: closed before anyone was included; most items make no sense for it
    nobody = _evidence("B1:recruited", quote="nombre de personnes analysées : 0")
    judged = judged_with_only({"B1:recruited": nobody})
    assert judged["label"] == "nobody took part" and judged["parts"]["F4"] == "missing"
    # a count above zero, or a zero that is not on its page, is no such trial
    some = _evidence("B1:recruited", quote="0 participants in arm A, 12 participants in arm B")
    assert judged_with(WITH_SECONDARY, {"B1:recruited": some})["label"] == "complete"
    unverified = _evidence("B1:recruited", quote="0 participants", verified=False)
    assert judged_with(WITH_SECONDARY, {"B1:recruited": unverified})["label"] == "undecided"


@pytest.mark.parametrize(
    "quote",
    [
        # as nine results summaries said it
        "Study LSTA1-P02 (BOLSTER) was terminated in Spain prior to any patients being enrolled.",
        "I hereby confirm that the STRIDER study did not enroll any patients.",
        "Trial has been ended (early termination) before any inclusion has been achieved.",
        "no participants were screened or enrolled",
        "No patients included/analysed.",
        "The trial could never be started because the financier discontinued the development of magrolimab",
        "No participants were enrolled in the trial nor received the investigational medicinal product ODM-111.",
        "The clinical trial was cancelled before it started.",
        "Consequently, the study was terminated before any participants were recruited or treated under the study protocol.",
        "No study centers were initiated and no patients were enrolled in this study prior to the end-of-trial notification.",
        # as eight more said it, found by hand among the trials with few of the items
        "This study was cancelled prior to enrollment of any study subjects and therefore no data was collected.",
        "This clinical trial was not initiated and, consequently, no trial results are available.",
        "did not proceed to enroll any participants",
        "The Rabiskimm trial was never started due to unavailability of vaccines (stock rupture at manufacturer).",
        "terminated without enrolling any subjects",
        "The trial was terminated without enrolling any patients.",
        "This study was finally not initiated.",
        "no participants were enrolled in the European Union or in any participating country.",
        # and as others may
        "Nobody was enrolled.",
        "The study was cancelled before it started.",
    ],
)
def test_that_nobody_took_part_counts_when_it_is_said_in_words(quote):
    assert requirements.says_nobody_took_part(quote)
    judged = judged_with_only({"B1:recruited": _evidence("B1:recruited", quote=quote)})
    assert judged["label"] == "nobody took part"


@pytest.mark.parametrize(
    "quote",
    [
        "No patients withdrew from the study.",
        "No patients included in the study died.",
        "Part B of this Clinical Trial was never initiated",
        "The Part 2 portion of the study was not initiated.",
        "The study was not initiated until March 2021.",
        "The trial did not start as planned.",
        # one country, phase or group of people only
        "The study was not initiated in Poland.",
        "No participants were enrolled in the study in Poland.",
        "No patients were screened or enrolled in Poland",
        "No patients were included in countries outside the EU",
        "No participants were enrolled in the EU/EEA for this clinical trial.",
        "had no participants screened or enrolled in any European Member State Concerned (MSC)",
        "no participants were included in the EU/EEA",
        "no participants were enrolled in the European Union",
        "No participants were enrolled in any participating country in Asia.",
        "The trial was terminated without enrolling any patients in Poland.",
        "The site was closed without enrolling any patients in Part 2.",
        "The study was stopped prior to enrollment of any subjects in cohort 3.",
        "The German study was never started.",
        "The Extension study was never started.",
        "The Follow-up study was not initiated.",
        "The Phase 3 study was never started.",
        "Informed consent was obtained before enrollment of any subjects.",
        "No subjects were enrolled in the Optimal Dose/Phase 3 Part of the study.",
        "No participants were enrolled in Phase 3 base and extension period.",
        "The study did not include any patients over 75.",
        "No patients were treated with placebo.",
        "No participants had serious side effects.",
        "Treatment was stopped before the end of the study.",
    ],
)
def test_words_about_something_else_do_not_say_that_nobody_took_part(quote):
    assert not requirements.says_nobody_took_part(quote)


def test_nobody_in_one_part_of_the_trial_is_not_nobody_in_the_trial():
    # another quote counts people who took part, also one of the same item
    one_part = _evidence("B1:recruited", quote="In Part 2 no participants were enrolled.")
    side_effects = _evidence("E2", quote="12 participants had a side effect")
    assert judged_with_only({"B1:recruited": one_part, "E2": side_effects})["label"] == "incomplete"
    withdrawn = _evidence("B1:withdrawn", quote="4 patients withdrew")
    assert judged_with_only({"B1:recruited": one_part, "B1:withdrawn": withdrawn})["label"] == "incomplete"
    # a date is not a count of people
    end = _evidence("E2", quote="0 participants had a side effect until 20-OCT-2024")
    assert judged_with_only({"B1:recruited": one_part, "E2": end})["label"] == "nobody took part"


@pytest.mark.parametrize("recruited", ["0 patients were enrolled", "No patients were enrolled."])
def test_people_who_were_only_screened_did_not_take_part(recruited):
    nobody = _evidence("B1:recruited", quote=recruited)
    screened = _evidence("A7:countries", quote="12 patients were screened, 0 patients were enrolled")
    assert judged_with_only({"B1:recruited": nobody, "A7:countries": screened})["label"] == "nobody took part"


def test_nobody_outside_the_eu_does_not_say_how_many_took_part_in_each_country():
    abroad = _evidence("A7:countries", quote="No patients were included in countries outside the EU")
    questions = requirements.questions_for(ANNEX, WITH_SECONDARY)
    _judged, trace = requirements.judge(ANNEX, questions, everything_reported(questions) | {"A7:countries": abroad})
    assert trace["A7:countries"]["answer"] == "undecided"


def test_each_question_says_what_it_came_to():
    questions = requirements.questions_for(ANNEX, WITH_SECONDARY)
    evidence = everything_reported(questions)
    evidence["A5:analysis_date"] = not_found("A5:analysis_date")
    evidence["B2"] = not_found("B2")
    evidence["C2"] = _evidence("C2", kind="partial_result", quote="12 women, 12 men")
    _judged, trace = requirements.judge(ANNEX, questions, evidence)
    answers = [trace[key]["answer"] for key in ("A5:stage", "A5:analysis_date", "B2", "C2")]
    assert answers == ["reported", "missing", "not applicable", "partly reported"]
    assert "answer" not in trace["A5"]


def test_a_label_for_a_zero_count_needs_a_question_that_counts_people(tmp_path, monkeypatch):
    monkeypatch.setattr(requirements, "files", FolderOf(tmp_path))
    broken = json.loads(ANNEX.text)
    broken["labels"][0]["when_zero"] = "A2"
    write_set(tmp_path, "annex-iv", broken)
    with pytest.raises(ValueError, match="needs a count_stated requirement"):
        requirements.load("annex-iv")


def test_a_set_with_item_answers_has_no_inferences(tmp_path, monkeypatch):
    monkeypatch.setattr(requirements, "files", FolderOf(tmp_path))
    both = json.loads(SET.text)
    both["item_answers"] = True
    write_set(tmp_path, "three-questions", both)
    with pytest.raises(ValueError, match="a set with item_answers can't have inferences"):
        requirements.load("three-questions")


def test_a_checked_trial_keeps_the_answer_to_each_item(conn):
    trial = seed(conn)
    run_id = start_a_run(conn, ANNEX)
    settings = small_settings({"requirements": "annex-iv", "second_try_pages": 0})
    # a model that finds nothing in the whole document
    nothing = []
    for question in ev.preview_trial(conn, trial, ANNEX)[0]:
        nothing.append(answer(question.key, found=False, kind="other"))
    result = ev.check_trial(conn, FakeClient(nothing), run_id, trial, settings, load_prompt("evidence"), ANNEX)
    assert (result.label, result.error) == ("incomplete", None)
    kept = checks_db.judgements(conn, run_id)[trial].parts
    assert set(kept) == set(ITEMS)
    assert kept["A1"] == "missing" and kept["B2"] == "not applicable" and kept["D3"] == "not applicable"


def test_the_trial_page_shows_the_answer_to_each_item(admin_client, app_conn):
    trial = seed(app_conn)
    run_id = start_a_run(app_conn, ANNEX)
    nothing = [answer("A1:title", quote="24 participants were randomised", page=2), answer("F4", found=False)]
    settings = small_settings({"requirements": "annex-iv", "second_try_pages": 0})
    ev.check_trial(app_conn, FakeClient(nothing), run_id, trial, settings, load_prompt("evidence"), ANNEX)
    page = admin_client.get(f"/trials/{trial}?run={run_id}").text
    assert "F4 missing" in page and "of the items are reported in full" in page
    assert "Results reported in full: the 24 items of Annex IV" in admin_client.get("/requirements").text


def test_the_setup_of_the_24_items_reads_a_results_summary_whole():
    settings = check_settings.load("annex-iv")
    assert settings.requirements == "annex-iv" and ANNEX.read_first == ("results-summary",)
    assert settings.whole_pages >= 100


def test_a_setup_the_reviewers_cannot_be_compared_with_can_be_tried_out_on_their_trials(
    app_conn, tmp_path, monkeypatch
):
    gates = fake_workflow(app_conn, monkeypatch, tmp_path, "not full")
    report = tmp_path / "report.md"
    arguments = [
        "gold",
        "eval",
        "--dataset",
        "test/v1",
        "--gates",
        str(gates),
        "--config",
        "three-questions",
        "--report",
        str(report),
    ]
    refused = CliRunner().invoke(cli.app, arguments)
    assert refused.exit_code != 0 and "three-questions checks three-questions" in " ".join(refused.output.split())
    result = CliRunner().invoke(cli.app, [*arguments, "--unscored"])
    assert result.exit_code == 0, result.output
    text = report.read_text()
    assert "without labels" in text and "| Part | Answers |" in text and f"| {CT} | undecided |" in text

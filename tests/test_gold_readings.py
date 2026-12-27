"""What people who checked trials by hand would call our result, read from the answers to the 24 items
(gold/readings, ADR-011)."""

import json

import pytest

from trialwatch.checks import settings as check_settings
from trialwatch.gold import datasets, readings

READING = readings.load("eu-ctr-results")


def read(answers, label="incomplete"):
    trace = {}
    for key, answer in answers.items():
        trace[key] = {"value": None, "rule": "a rule", "answer": answer}
    # a part's own entry has no answer
    trace["D2"] = {"value": True, "rule": "every question"}
    return readings.read(READING, label, trace)


def test_every_dataset_is_read_from_the_check_that_runs():
    for ref in datasets.dataset_refs():
        reading = readings.load(datasets.load(ref).requirements)
        assert reading.requirements == check_settings.load(check_settings.DEFAULT).requirements
        assert list(reading.parts) == datasets.load(ref).parts


def test_a_trial_is_full_when_it_gives_the_participants_and_every_primary_end_point():
    ours = read({"B1:recruited": "reported", "D2:11": "reported", "D2:12": "partly reported"})
    assert ours.parts == {"participants": True, "outcomes": True, "cancelled": False} and ours.label == "full"


@pytest.mark.parametrize(
    ("answers", "outcomes", "label"),
    [
        ({"B1:recruited": "reported", "D2:11": "reported", "D2:12": "missing"}, False, "not full"),
        ({"B1:recruited": "reported", "D2:11": "undecided", "D2:12": "missing"}, False, "not full"),
        ({"B1:recruited": "reported", "D2:11": "undecided", "D2:12": "reported"}, None, "undecided"),
        # an end point whose part of the trial never started is left out
        ({"B1:recruited": "reported", "D2:11": "reported", "D2:12": "not applicable"}, True, "full"),
        ({"B1:recruited": "reported", "D2:11": "not applicable"}, None, "undecided"),
        # the statistics are a question of their own, which the reviewers did not ask
        ({"B1:recruited": "reported", "D2:11": "reported", "D2:statistics": "missing"}, True, "full"),
        ({"B1:recruited": "missing", "D2:11": "reported"}, True, "not full"),
    ],
)
def test_the_primary_end_points_together_decide_the_outcomes(answers, outcomes, label):
    ours = read(answers)
    assert (ours.parts["outcomes"], ours.label) == (outcomes, label)


def test_a_trial_in_which_nobody_took_part_is_cancelled_and_not_full():
    ours = read({"B1:recruited": "reported", "D2:11": "not applicable"}, label="nobody took part")
    assert ours.parts["cancelled"] is True and ours.label == "not full"


def test_a_judgement_without_its_rules_leaves_every_part_open():
    ours = readings.read(READING, "incomplete", None)
    assert ours.parts == {"participants": None, "outcomes": None, "cancelled": None} and ours.label == "undecided"


def test_only_the_questions_the_reviewers_answered_too_are_listed_under_an_item():
    asked = ["A1:title", "B1:recruited", "B1:withdrawn", "D2:11", "D2:statistics", "D3:21"]
    assert [key for key in asked if readings.follows_from(READING, key)] == ["B1:recruited", "D2:11"]


class FolderOf:
    def __init__(self, folder):
        self.folder = folder

    def __call__(self, package):
        return self.folder


@pytest.mark.parametrize(
    ("part", "source", "problem"),
    [
        ("participants", {"requirement": "Z9"}, "follows from an unknown requirement 'Z9'"),
        ("cancelled", {"label": "gone", "unless": "participants"}, "follows from an unknown label 'gone'"),
        ("cancelled", {"label": "nobody took part", "unless": "later"}, "names 'later', which is no part before it"),
    ],
)
def test_a_reading_that_names_what_the_check_does_not_have_is_refused(tmp_path, monkeypatch, part, source, problem):
    given = json.loads(readings.files("trialwatch.gold.readings").joinpath("eu-ctr-results.json").read_text())
    given["name"] = "broken"
    given["parts"][part] = source
    (tmp_path / "broken.json").write_text(json.dumps(given))
    monkeypatch.setattr(readings, "files", FolderOf(tmp_path))
    with pytest.raises(ValueError, match=problem):
        readings.load("broken")


def test_an_answer_from_a_study_report_counts_as_what_the_summary_said():
    """The reviewers read results summaries only."""
    trace = {
        "B1:recruited": {"answer": "reported"},
        "D2:11": {"answer": "reported", "first_answer": "missing"},
        "D2:12": {"answer": "reported", "first_answer": "partly reported"},
    }
    assert readings.read(READING, "complete", trace).label == "not full"
    del trace["D2:11"]
    assert readings.read(READING, "complete", trace).label == "full"

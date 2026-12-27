"""Gold datasets as versioned files (ADR-003): the Bruckner converter, the lock, search, comparison,
and the web pages that put our judgements next to the items."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_evidence import ANNEX, CT, PROMPT, FakeClient, item_answers, seed, start_a_run

from trialwatch.checks import evidence as ev
from trialwatch.db import checks as checks_db
from trialwatch.db.core import Identifier
from trialwatch.checks import settings as check_settings
from trialwatch.gold import datasets, readings
from trialwatch.gold.converters import bruckner
from trialwatch.web import app as web
from trialwatch.db import overview
from trialwatch.gold import views as gold_views

# what each label means next to a gold label: the labels of the reading the reviewers' answers go by
LABELS = readings.load("eu-ctr-results").labels

ITEMS_SETUP = check_settings.load(check_settings.DEFAULT)
ROOT = Path(__file__).parent.parent
BRUCKNER = ROOT / "data" / "bruckner"
REPO_GOLD = ROOT / "data" / "gold"


def an_item(key=CT, label="full", parts=None, reviews=None, comment=None):
    if parts is None:
        parts = {"participants": True, "outcomes": True, "cancelled": False}
    if reviews is None:
        reviews = []
    return datasets.Item(
        key=key, identifiers=[Identifier("eu-ct", key)], title="A test trial", expected_parts=parts,
        expected_label=label, reviews=reviews, reviewers_agreed=None, comment=comment, evidence=[], details={},
    )


def a_meta(version="v1", as_of=None):
    return {
        "name": "test", "version": version, "title": "Test", "description": "For tests", "citation": None,
        "url": None, "requirements": "eu-ctr-results", "parts": ["participants", "outcomes", "cancelled"],
        "labels": ["full", "not full"], "evidence": {"document_kinds": [], "as_of": as_of, "description": ""},
        "built_from": [], "built_with": "tests", "items": 1,
    }


def test_the_released_bruckner_version_is_rebuilt_byte_for_byte():
    meta, items = bruckner.build(BRUCKNER)
    files = datasets.files_of(meta, items)
    lock = datasets.read_lock(REPO_GOLD)
    assert lock[f"{meta['name']}/{meta['version']}"] == datasets.file_hashes(files)
    for name, content in files.items():
        assert (REPO_GOLD / "bruckner" / "2026-03-16" / name).read_bytes() == content
    assert datasets.lock_problems(REPO_GOLD) == []


def test_bruckner_items_carry_the_consensus_and_their_label():
    dataset = datasets.load("bruckner/2026-03-16", REPO_GOLD)
    labelled = []
    for item in dataset.items:
        if item.expected_label is not None:
            labelled.append(item)
    assert (len(dataset.items), len(labelled)) == (277, 206)
    item = datasets.find_item(dataset, "2023-508777-91-00")
    assert item.expected_label == "not full"
    assert item.expected_parts == {"participants": True, "outcomes": False, "cancelled": False}
    assert item.identifiers == [Identifier("eu-ct", "2023-508777-91-00")]
    assert "\n" not in item.title


def test_a_released_version_cannot_change(tmp_path):
    ref, written = datasets.write_version(tmp_path, a_meta(), [an_item()])
    assert (ref, written) == ("test/v1", True)
    assert datasets.write_version(tmp_path, a_meta(), [an_item()]) == ("test/v1", False)
    with pytest.raises(datasets.VersionIsFixed):
        datasets.write_version(tmp_path, a_meta(), [an_item(label="not full")])
    assert datasets.write_version(tmp_path, a_meta("v2"), [an_item(label="not full")]) == ("test/v2", True)
    (tmp_path / "test" / "v1" / "items.jsonl").write_text("{}\n")
    assert datasets.lock_problems(tmp_path) == ["test/v1: items.jsonl changed since it was released"]


def test_refs_never_reach_outside_the_gold_folder(tmp_path):
    datasets.write_version(tmp_path, a_meta(), [an_item()])
    for ref in ("../test/v1", "test/../test", "test", "test/v1/x", "test/.hidden"):
        with pytest.raises(FileNotFoundError):
            datasets.load(ref, tmp_path)
    # a link in the gold folder to a dataset elsewhere is not followed
    elsewhere = tmp_path.parent / f"{tmp_path.name}-elsewhere"
    datasets.write_version(elsewhere, a_meta(), [an_item()])
    (tmp_path / "linked").symlink_to(elsewhere / "test")
    with pytest.raises(FileNotFoundError):
        datasets.load("linked/v1", tmp_path)
    assert datasets.load("test/v1", tmp_path).version == "v1"


def test_search_reads_identifiers_titles_and_every_comment():
    review = datasets.Review("first", {"participants": True}, None, "Terminated early with 5 patients")
    other = datasets.Review("second", {"participants": False}, None, None)
    item = an_item(reviews=[review, other], comment="final call")
    assert datasets.matches_text(item, "terminated 5 PATIENTS")
    assert datasets.matches_text(item, CT)
    assert not datasets.matches_text(item, "terminated nobody")
    assert datasets.reviewers_disagreed(item)
    assert not datasets.reviewers_disagreed(an_item(reviews=[review]))


def test_comparison_counts_a_false_accusation_and_leaves_open_answers_out():
    parts = ["participants", "outcomes", "cancelled"]
    gold = an_item(parts={"participants": True, "outcomes": True, "cancelled": None})
    ours = {"participants": True, "outcomes": False, "cancelled": False}
    result = datasets.compare(gold, parts, ours, "not full", LABELS)
    assert result.parts == {"participants": "agree", "outcomes": "disagree", "cancelled": "no gold"}
    assert (result.label, result.false_accusation) == ("disagree", True)
    undecided = datasets.compare(gold, parts, {"participants": None}, "undecided", LABELS)
    assert (undecided.parts["participants"], undecided.label) == ("ours open", "ours open")
    assert datasets.compare(an_item(label=None), parts, ours, "full", LABELS).label == "no gold"


def test_the_gold_page_puts_our_latest_judgement_next_to_the_item(conn, tmp_path):
    trial = seed(conn)
    ev.run(conn, FakeClient(item_answers()), [trial], ITEMS_SETUP, PROMPT)
    datasets.write_version(tmp_path, a_meta(), [an_item(), an_item(key="1999-000000-00-99", label=None)])
    rows = gold_views.gold_rows(conn, datasets.load("test/v1", tmp_path))
    assert rows[0].trial_id == trial
    # our check says end point 12 was not analysed: "not full" where the gold label is "full"
    assert (rows[0].judgement.label, rows[0].ours.label, rows[0].comparison.label) == (
        "incomplete", "not full", "disagree")
    assert rows[0].comparison.false_accusation
    assert (rows[1].trial_id, rows[1].comparison) == (None, None)
    summary = gold_views.gold_summary(rows)
    assert (summary.items, summary.labelled, summary.synced, summary.checked) == (2, 1, 1, 1)
    assert summary.false_accusations == 1


def test_a_judgement_that_read_a_document_posted_after_the_reviewers_day_is_set_aside(conn, tmp_path):
    trial = seed(conn)
    # the results summary we read was posted on the day the reviewers read theirs
    conn.execute("UPDATE core.document_version SET published_at = '2025-11-10T08:00:00Z'")
    ev.run(conn, FakeClient(item_answers()), [trial], ITEMS_SETUP, PROMPT)
    datasets.write_version(tmp_path, a_meta(as_of="2025-11-10"), [an_item()])
    dataset = datasets.load("test/v1", tmp_path)
    rows = gold_views.gold_rows(conn, dataset)
    assert (rows[0].trial_id, rows[0].set_aside, rows[0].comparison) == (trial, True, None)
    summary = gold_views.gold_summary(rows)
    assert (summary.synced, summary.set_aside, summary.checked, summary.false_accusations) == (1, 1, 0, 0)
    assert not gold_views.set_aside(dataset, None)
    assert not gold_views.set_aside(dataset, datetime(2025, 11, 9, 23, 59, tzinfo=UTC))
    assert gold_views.set_aside(dataset, datetime(2025, 11, 10, 0, 0, tzinfo=UTC))


def test_the_gold_pages_render_and_unknown_items_are_404(admin_client, monkeypatch):
    monkeypatch.setenv("TRIALWATCH_GOLD_DIR", str(REPO_GOLD))
    # gold datasets are for staff (ADR-007)
    public = TestClient(web.app).get("/gold/bruckner/2026-03-16/2023-508777-91-00")
    assert public.status_code == 401
    client = admin_client
    page = client.get("/gold", params={"q": "terminated", "label": "not full"})
    assert page.status_code == 200
    assert "2023-508777-91-00" in page.text
    item = client.get("/gold/bruckner/2026-03-16/2023-508777-91-00")
    assert item.status_code == 200
    assert "Transfer evidence from CTIS" in item.text
    assert client.get("/gold/bruckner/2026-03-16/nope").status_code == 404
    assert client.get("/gold/nope/v1/x").status_code == 404


def test_a_trial_page_lists_the_gold_items_naming_it(conn, tmp_path, monkeypatch):
    trial = seed(conn)
    ev.run(conn, FakeClient(item_answers()), [trial], ITEMS_SETUP, PROMPT)
    # a newer run, still going: its judgement is not compared until it has ended
    running = start_a_run(conn, ANNEX)
    checks_db.save_judgement(conn, running, trial, parts={"F4": "reported"}, label="complete", served_by=[],
                             record_id=None, document_versions=[], duration_ms=0, error=None)
    datasets.write_version(tmp_path, a_meta(), [an_item(), an_item(key="1999-000000-00-99")])
    monkeypatch.setenv("TRIALWATCH_GOLD_DIR", str(tmp_path))
    identifiers = overview.trial_identifiers(conn, trial)
    judgements = overview.trial_judgements(conn, trial)
    assert (judgements[0].run_id, judgements[0].run_status) == (running, "running")
    found = gold_views.gold_items_for(identifiers, judgements)
    assert len(found) == 1
    dataset, item, ours, comparison = found[0]
    assert (dataset.ref, item.key, ours.label, comparison.label) == ("test/v1", CT, "not full", "disagree")


def test_the_comparison_shows_the_peoples_answer_next_to_our_published_result(app_conn, admin_client, tmp_path,
                                                                              monkeypatch):
    """Staff see each gold item, the hand-checked answer next to TrialWatch's published result, and how often they
    agree. The page is hidden for now: the public can't open it, and no menu names it (ADR-011)."""
    datasets.write_version(tmp_path, a_meta(), [an_item(label="full")])
    monkeypatch.setenv("TRIALWATCH_GOLD_DIR", str(tmp_path))
    before = admin_client.get("/comparison").text
    assert CT in before and "not in TrialWatch</span>" in before
    trial = seed(app_conn)
    ev.run(app_conn, FakeClient(item_answers()), [trial], ITEMS_SETUP, PROMPT)
    page = admin_client.get("/comparison")
    assert page.status_code == 200
    assert "How often TrialWatch agrees" in page.text and "Published here with the authors" not in page.text
    # ours reads as "not full": against people's "full" it disagrees, and is counted as such
    assert f'href="/trials/{trial}">evidence' in page.text and '<span class="badge not-full">disagree</span>' in page.text
    assert "<b><span class=\"flag\">1</span></b>" in page.text
    assert CT not in admin_client.get("/comparison", params={"ours": "agree"}).text
    assert CT in admin_client.get("/comparison", params={"ours": "false-accusation"}).text
    assert 'href="/comparison"' not in page.text.split("</nav>")[0]
    public = TestClient(web.app)
    assert public.get("/comparison").status_code == 401
    assert public.get("/gold").status_code == 401


def test_the_comparison_offers_every_hand_checked_dataset_to_compare_with(admin_client, tmp_path, monkeypatch):
    datasets.write_version(tmp_path, a_meta("v1"), [an_item(label="full")])
    datasets.write_version(tmp_path, a_meta("v2"), [an_item(label="not full")])
    monkeypatch.setenv("TRIALWATCH_GOLD_DIR", str(tmp_path))
    page = admin_client.get("/comparison").text
    # one card per dataset, the newest shown below by default, the other offered
    assert page.count('class="panel dataset-card') == 2 and "Version v1" in page and "Version v2" in page
    assert 'href="/comparison?dataset=test/v1">Compare with this one →</a>' in page
    chosen = admin_client.get("/comparison", params={"dataset": "test/v1"}).text
    assert 'href="/comparison?dataset=test/v2">Compare with this one →</a>' in chosen
    assert '<input type="hidden" name="dataset" value="test/v1">' in chosen
    # a dataset that doesn't exist shows the default one, never a path built from the request
    assert admin_client.get("/comparison", params={"dataset": "../../etc"}).status_code == 200

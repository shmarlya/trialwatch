"""The addresses that answer programs with JSON (web/api.py, ADR-015): the same search and the same published
results as the public pages, and nothing of a trial that is hidden or not published."""

import pytest
from fastapi.testclient import TestClient
from test_evidence import CT, seed
from test_items import COUNT, PAGES, SECOND, judged_items, judged_with_other_questions
from test_parts import (
    ANNEX,
    DECLARATION,
    REPORT,
    SHORT_SUMMARY,
    SUMMARY,
    WITH_DECLARATION,
    Reader,
    check,
    seed_documents,
)
from test_search_web import IN_LYON, NEAR_PARIS, trials  # noqa: F401  (a fixture)

from trialwatch import telemetry
from trialwatch.db import checks as checks_db
from trialwatch.db import core
from trialwatch.web import app as web


@pytest.fixture
def public():
    return TestClient(web.app)


def test_the_search_answers_like_the_page(public, trials):  # noqa: F811
    response = public.get("/api/recruiting", params={"what": "diabetes", "where": "Paris"})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    answer = response.json()
    assert (answer["total"], answer["page"], answer["pages"], answer["places_missing"]) == (1, 1, 1, False)
    assert "near Paris, France" in answer["read_as"]
    [trial] = answer["trials"]
    assert trial["number"] == NEAR_PARIS and trial["title"] == "Semaglutide in type 2 diabetes"
    assert trial["nearest_site"]["city"] == "Villejuif" and trial["nearest_site"]["distance_km"] < 20
    assert trial["recruiting_in"] == ["France"] and NEAR_PARIS in trial["register_url"]
    assert public.get(trial["page"]).status_code == 200
    everywhere = public.get("/api/recruiting", params={"q": "diabetes"}).json()
    assert {found["number"] for found in everywhere["trials"]} == {NEAR_PARIS, IN_LYON}
    assert everywhere["trials"][0]["nearest_site"] is None


def test_a_search_for_nothing_is_refused_and_a_search_is_private(public, app_conn):
    assert public.get("/api/recruiting").status_code == 400
    assert telemetry.is_private("/api/recruiting")


def test_a_hidden_trial_is_not_found_by_the_search(public, app_conn, trials):  # noqa: F811
    core.set_pending(app_conn, trials[NEAR_PARIS], "test")
    assert public.get("/api/recruiting", params={"what": "diabetes", "where": "Paris"}).json()["total"] == 0


def test_a_published_result_has_every_item_with_its_quotes(public, app_conn):
    trial = seed(app_conn, pages=PAGES)
    judged_items(app_conn, trial, lacking=("F4", "A5:analysis_date"))
    answer = public.get(f"/api/results/{CT.lower()}").json()
    assert (answer["number"], answer["page"], answer["share_reported"]) == (CT, f"/trials/{trial}", 91)
    assert (answer["withdrawn"], answer["nobody_took_part"], answer["unread"]) == (None, False, None)
    items = {item["code"]: item for item in answer["items"]}
    assert len(items) == 24
    assert (items["F4"]["answer"], items["A5"]["answer"], items["B3"]["answer"]) == (
        "missing",
        "partly reported",
        "reported",
    )
    [lacking] = items["F4"]["questions"]
    assert lacking["answer"] == "missing" and lacking["quote"] is None
    found = items["B3"]["questions"][0]
    assert (found["quote"], found["page_no"]) == (COUNT, 2)
    assert public.get(found["document"]).status_code == 200


def test_without_a_published_result_nothing_is_found(public, app_conn):
    trial = seed(app_conn, pages=PAGES)
    # not checked yet, a check of another kind only, an unknown number, no number at all
    assert public.get(f"/api/results/{CT}").status_code == 404
    judged_with_other_questions(app_conn, trial)
    assert public.get(f"/api/results/{CT}").status_code == 404
    unknown = public.get(f"/api/results/{SECOND}")
    # the server for companies knows this answer by its words
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "TrialWatch has no published result for this EU trial number"}
    assert public.get("/api/results/%00").status_code == 404


def test_a_hidden_trial_has_no_result_and_a_withdrawn_one_only_says_so(public, app_conn):
    trial = seed(app_conn, pages=PAGES)
    core.act_as(app_conn, "test-person")
    run_id = judged_items(app_conn, trial)
    core.act_as(app_conn, "test-person")
    core.set_pending(app_conn, trial, "a note for staff")
    assert public.get(f"/api/results/{CT}").status_code == 404
    core.show_again(app_conn, trial)
    assert public.get(f"/api/results/{CT}").status_code == 200
    checks_db.withdraw_judgement(app_conn, run_id, trial, "read the wrong page")
    answer = public.get(f"/api/results/{CT}").json()
    assert answer["withdrawn"]["reason"] == "read the wrong page"
    assert answer["items"] == [] and answer["share_reported"] is None


@pytest.mark.parametrize("found", ["nobody took part", "unread"])
def test_a_withdrawn_result_gives_nothing_of_what_the_check_found(public, app_conn, found):
    trial = seed(app_conn, pages=PAGES)
    run_id = judged_items(app_conn, trial)
    if found == "unread":
        app_conn.execute("UPDATE checks.judgement SET unread = 'damaged' WHERE run_id = %s", (run_id,))
    else:
        app_conn.execute("UPDATE checks.judgement SET label = %s WHERE run_id = %s", (found, run_id))
    before = public.get(f"/api/results/{CT}").json()
    assert before["nobody_took_part"] or before["unread"] == "damaged"
    core.act_as(app_conn, "test-person")
    checks_db.withdraw_judgement(app_conn, run_id, trial, "read the wrong page")
    answer = public.get(f"/api/results/{CT}").json()
    assert answer["withdrawn"]["reason"] == "read the wrong page"
    assert (answer["nobody_took_part"], answer["unread"], answer["only_study_report"]) == (None, None, None)


def test_what_only_the_study_report_has_is_marked(public, app_conn):
    trial = seed_documents(app_conn, {SUMMARY: SHORT_SUMMARY, REPORT: WITH_DECLARATION})
    check(app_conn, Reader({"F4": [(DECLARATION, "other")]}), trial, ANNEX)
    answer = public.get(f"/api/results/{CT}").json()
    assert answer["only_study_report"] is False
    items = {item["code"]: item for item in answer["items"]}
    assert [question["only_in"] for question in items["F4"]["questions"]] == ["study report"]


def test_a_trial_with_only_a_study_report_says_so(public, app_conn):
    trial = seed_documents(app_conn, {REPORT: WITH_DECLARATION})
    check(app_conn, Reader({"F4": [(DECLARATION, "other")]}), trial, ANNEX)
    assert public.get(f"/api/results/{CT}").json()["only_study_report"] is True

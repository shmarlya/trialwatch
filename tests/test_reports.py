"""The public reports: checked trials by result per country (on a world map) and per primary sponsor, and
each country's sponsors and each sponsor's countries (web/reports.py, db/reports.py)."""

import json
import re
import threading

import psycopg
import pytest

from conftest import signed_in_client
from fastapi.testclient import TestClient
from psycopg import pq
from test_home_charts import checked_trials

from trialwatch.db import core
from trialwatch.db import reports as reports_db
from trialwatch.geo import countries
from trialwatch.jobs import worker
from trialwatch.web import app as web

SET = "annex-iv"


def test_every_name_a_source_gives_a_country_has_the_code_the_map_knows():
    assert countries.map_code("Spain") == "ES" and countries.map_code("Deutschland") == "DE"
    assert countries.map_code("United States") == "US" and countries.map_code("Korea, Republic of") == "KR"
    assert countries.map_code("Russian Federation") == "RU" and countries.map_code("Côte d’Ivoire") == "CI"
    assert countries.map_code("Atlantis") is None and countries.map_code(None) is None


def test_sponsors_and_their_countries_count_each_trials_current_published_result(app_conn):
    checked_trials(app_conn)
    [acme] = reports_db.sponsors(app_conn, SET)
    # three checked trials (the withdrawn one left out), in two countries
    assert (acme.name, acme.complete, acme.incomplete, acme.undecided, acme.total, acme.countries) == (
        "Acme",
        1,
        1,
        1,
        3,
        2,
    )
    assert [row.total for row in reports_db.sponsors(app_conn, SET, country="Belgium")] == [2]
    assert reports_db.sponsors(app_conn, SET, search="nobody") == []
    by_country = {
        row.name: (row.complete, row.incomplete, row.undecided)
        for row in reports_db.sponsor_countries(app_conn, SET, acme.id)
    }
    assert by_country == {"Spain": (1, 1, 0), "Belgium": (1, 0, 1)}
    spain = reports_db.totals(app_conn, SET, country="Spain", organisation_id=acme.id)
    assert (spain.total, spain.complete) == (2, 1)


def test_the_country_report_draws_the_map_and_opens_each_countrys_report(app_conn):
    checked_trials(app_conn)
    public = TestClient(web.app)
    page = public.get("/reports/countries").text
    values = json.loads(re.search(r'<script type="application/json" id="world-map-data">(.*?)</script>', page).group(1))
    assert (
        values["ES"]["total"] == 2
        and values["ES"]["share"] == 75
        and values["BE"]["link"] == "/reports/countries/Belgium"
    )
    # the library is served from here, and no flag image from another site
    assert (
        "/static/vendor/svgmap-2.21.0/svgMap.min.js" in page
        and "/static/vendor/svg-pan-zoom-3.6.2/svg-pan-zoom.min.js" in page
    )
    assert public.get("/static/vendor/svgmap-2.21.0/svgMap.min.js").status_code == 200
    assert 'flagType: "emoji"' in public.get("/static/reports.js").text
    assert '<a href="/reports/countries/Spain">Spain</a>' in page
    # the picker opens the report
    picked = public.get("/reports/countries", params={"country": "Belgium"}, follow_redirects=False)
    assert picked.status_code == 303 and picked.headers["location"] == "/reports/countries/Belgium"
    belgium = public.get("/reports/countries/Belgium").text
    assert "Checked trials running here" in belgium and "Acme" in belgium and "evidence →" in belgium
    assert public.get("/reports/countries/Atlantis").status_code == 404
    assert '<a href="/reports" aria-current="page">Reports</a>' in belgium


def test_the_sponsor_report_lists_every_sponsor_and_one_sponsors_countries(app_conn):
    checked_trials(app_conn)
    public = TestClient(web.app)
    [acme] = reports_db.sponsors(app_conn, SET)
    every = public.get("/reports/sponsors").text
    assert f'<a href="/reports/sponsors/{acme.id}">Acme</a>' in every and "data-sortable" in every
    assert "No sponsor matches." in public.get("/reports/sponsors", params={"q": "nobody"}).text
    page = public.get(f"/reports/sponsors/{acme.id}").text
    assert "Checked trials it sponsors" in page and "Its trials" in page
    in_spain = public.get(f"/reports/sponsors/{acme.id}", params={"country": "Spain"}).text
    assert "Its trials in Spain" in in_spain and "Its checked trials in Spain" in in_spain
    assert public.get("/reports/sponsors/999999").status_code == 404
    assert public.get("/reports", follow_redirects=False).headers["location"] == "/reports/countries"


def test_a_country_spelled_in_other_letter_case_counts_once_as_its_trial_list_does(app_conn):
    from trialwatch.db import overview

    checked_trials(app_conn)
    found = overview.PublicFilter(country="Spain")
    before = (
        {row.name: row.total for row in overview.reported_by_country(app_conn, SET)}["Spain"],
        overview.published_trial_count(app_conn, SET, found),
    )
    # one trial's Spanish site written in capitals by its source: Spain still counts it, once, as its list does
    app_conn.execute(
        "UPDATE core.trial_location SET country = 'SPAIN' WHERE id = (SELECT min(id) FROM core.trial_location "
        "WHERE country = 'Spain')"
    )
    reports_db.refresh(app_conn)
    rows = {row.name.lower(): row.total for row in overview.reported_by_country(app_conn, SET)}
    assert (rows["spain"], overview.published_trial_count(app_conn, SET, found)) == before
    assert len([name for name in rows if name == "spain"]) == 1
    # a link with another spelling (a sponsor's page names it as its trials do) opens the country shown
    shown = next(row.name for row in overview.reported_by_country(app_conn, SET) if row.name.lower() == "spain")
    other = "Spain" if shown != "Spain" else "SPAIN"
    opened = TestClient(web.app).get(f"/reports/countries/{other}", follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"] == f"/reports/countries/{shown}"


def test_what_the_reports_count_is_worked_out_again_after_it_changes(app_conn):
    checked_trials(app_conn)
    assert not reports_db.stale(app_conn)
    [acme] = reports_db.sponsors(app_conn, SET)
    # a source gives one trial a site in France: noted, and counted once worked out again
    trial_id = app_conn.execute("SELECT min(trial_id) FROM checks.reported_trial").fetchone()[0]
    core.set_trial_locations(
        app_conn, trial_id, "ctis", [core.Location("Spain"), core.Location("Belgium"), core.Location("France")]
    )
    assert reports_db.stale(app_conn)
    assert reports_db.sponsors(app_conn, SET)[0].countries == acme.countries
    assert reports_db.refresh(app_conn) and not reports_db.stale(app_conn)
    assert reports_db.sponsors(app_conn, SET)[0].countries == acme.countries + 1
    assert reports_db.totals(app_conn, SET, country="france").total == 1


def test_the_sponsor_list_comes_in_pages(app_conn, monkeypatch):
    checked_trials(app_conn)
    assert reports_db.sponsor_count(app_conn, SET) == 1
    assert reports_db.sponsors(app_conn, SET, offset=1, limit=1) == []
    monkeypatch.setattr(reports_db, "SPONSORS_SHOWN", 1)
    public = TestClient(web.app)
    assert "1 sponsor" in public.get("/reports/sponsors").text
    # a page past the end, however far, shows the last one
    for page in (2, 10**12):
        past = public.get("/reports/sponsors", params={"page": page})
        assert past.status_code == 200 and "Acme" in past.text and "No checked trials yet." not in past.text


def test_a_withdrawal_leaves_the_reports_at_once_and_the_worker_catches_any_other_change(app_conn):
    checked_trials(app_conn)
    [acme] = reports_db.sponsors(app_conn, SET)
    run_id, trial_id = app_conn.execute(
        "SELECT run_id, trial_id FROM checks.judgement_current WHERE withdrawn_at IS NULL ORDER BY trial_id LIMIT 1"
    ).fetchone()
    moderator = signed_in_client(app_conn, "moderator")
    moderator.post(f"/trials/{trial_id}/judgements/{run_id}/withdraw", data={"note": "a wrong quote"})
    # worked out again after the answer was sent
    assert reports_db.sponsors(app_conn, SET)[0].total == acme.total - 1 and not reports_db.stale(app_conn)
    # a change made some other way (a merge on the site) is noted, and the worker's housekeeping counts it
    app_conn.execute("UPDATE core.organisation SET merged_into = NULL WHERE id = %s", (acme.id,))
    assert reports_db.stale(app_conn)
    worker.refresh_reports(app_conn)
    assert not reports_db.stale(app_conn)


def test_a_sponsor_removed_on_the_site_leaves_the_reports_at_once(app_conn):
    checked_trials(app_conn)
    [acme] = reports_db.sponsors(app_conn, SET)
    trial_id = app_conn.execute(
        "SELECT min(trial_id) FROM checks.reported_trial_sponsor WHERE organisation_id = %s", (acme.id,)
    ).fetchone()[0]
    moderator = signed_in_client(app_conn, "moderator")
    moderator.post(f"/trials/{trial_id}/sponsors/{acme.id}/remove")
    assert reports_db.sponsors(app_conn, SET)[0].total == acme.total - 1 and not reports_db.stale(app_conn)


def test_a_refresh_waits_for_one_already_running_and_goes_again(app_conn, other_session):
    key = core.lock_key(core.LOCK_REPORTS, 0)
    other_session.execute("SELECT pg_advisory_lock(%s)", (key,))
    # the worker's: another is at it, what changed stays noted for the next time
    assert not reports_db.refresh(app_conn)
    # a change on the site: once the running one is done, this one goes (it may have begun before the change)
    let_go = threading.Timer(0.3, other_session.execute, ("SELECT pg_advisory_unlock(%s)", (key,)))
    let_go.start()
    assert reports_db.refresh(app_conn, wait=True)
    let_go.join()


def test_a_refresh_on_a_connection_of_its_own_commits_and_lets_go_of_its_lock(other_session):
    other_session.execute("INSERT INTO checks.report_change (on_table) VALUES ('test')")
    assert reports_db.refresh(other_session) and not reports_db.stale(other_session)
    assert other_session.info.transaction_status == pq.TransactionStatus.IDLE
    key = core.lock_key(core.LOCK_REPORTS, 0)
    assert other_session.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0]
    other_session.execute("SELECT pg_advisory_unlock(%s)", (key,))


def test_a_refresh_that_fails_does_not_keep_the_worker_from_its_jobs(app_conn, database_url, monkeypatch):
    def full_disk(conn, wait=False):
        raise psycopg.errors.DiskFull("could not resize shared memory segment")

    monkeypatch.setattr(reports_db, "stale", lambda conn: True)
    monkeypatch.setattr(reports_db, "refresh", full_disk)
    # logged; the worker goes on to its jobs on the same connection
    worker.refresh_reports(app_conn)
    # a connection that went away is raised: the worker connects again
    gone = psycopg.connect(database_url)
    gone.close()
    monkeypatch.undo()
    with pytest.raises(psycopg.OperationalError):
        worker.refresh_reports(gone)

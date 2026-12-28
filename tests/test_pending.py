"""Pending trials (ADR-013): an admin hides a trial from the public everywhere, and shows it again. The tests
open every public page as a visitor before, during and after."""

import pytest
from conftest import signed_in_client
from fastapi.testclient import TestClient
from recruiting_trials import ManyCtis, listing, record
from test_evidence import CT, seed
from test_items import SECOND, judged_items
from test_sources_ctis import transfer

from trialwatch.db import core, overview
from trialwatch.db import items as items_db
from trialwatch.db import numbers as numbers_db
from trialwatch.db import reports as reports_db
from trialwatch.db import search as search_db
from trialwatch.sources import ctis
from trialwatch.trials import ingest
from trialwatch.web import app as web

SET = "annex-iv"
RECRUITING = "2026-500011-11-00"


@pytest.fixture
def checked(app_conn):
    """Two checked trials of one sponsor: one in Spain (the one a test hides), one in Belgium."""
    ids = {}
    for number, country in ((CT, "Spain"), (SECOND, "Belgium")):
        ids[number] = seed(app_conn, ct_number=number)
        core.act_as(app_conn, "test-person")
        core.set_trial_locations(app_conn, ids[number], "ctis", [core.Location(country, "Somewhere")])
        core.add_trial_sponsor(app_conn, ids[number], core.Sponsor(name="Acme", primary=True), "manual")
        judged_items(app_conn, ids[number], lacking=("F4",), quote="24 participants were randomised")
    return ids


@pytest.fixture
def recruiting(app_conn):
    core.act_as(app_conn, "test-person")
    fake = ManyCtis({RECRUITING: record(RECRUITING, title="Semaglutide in type 2 diabetes")}, [listing(RECRUITING)])
    ingest.sync_list(app_conn, core.registered_source(app_conn, "ctis"), ctis.CtisAdapter(fake))
    assert transfer(app_conn, fake, keys=[RECRUITING]).failed == {}
    return core.trials_with_scheme(app_conn, "eu-ct", [RECRUITING])[RECRUITING]


def public_paths(conn):
    """Every page that lists or counts trials for a visitor."""
    [acme] = reports_db.sponsors(conn, SET)
    paths = [
        "/",
        "/checked",
        f"/checked?q={CT}",
        "/checked?country=Spain",
        "/reports/countries",
        "/reports/countries/spain",
        "/reports/countries/belgium",
        "/reports/sponsors",
        f"/reports/sponsors/{acme.id}",
        "/reports/items",
        "/reports/items?item=F4",
        "/find",
        "/find?q=results",
        "/faq",
    ]
    for run in overview.runs(conn):
        paths.append(f"/runs/{run.id}")
    return paths


def pages_naming(conn, name):
    """The public pages, opened as a visitor, that name the trial."""
    visitor = TestClient(web.app)
    found = []
    for path in public_paths(conn):
        if name in visitor.get(path).text.replace(f'value="{name}"', ""):
            found.append(path)
    return found


def test_a_pending_trial_is_on_no_public_page_until_it_is_shown_again(app_conn, checked, admin_client):
    before = pages_naming(app_conn, CT)
    for path in ("/checked", "/reports/countries/spain", "/reports/items"):
        assert path in before
    set_to_pending = admin_client.post(
        f"/trials/{checked[CT]}/pending", data={"note": "a secret staff note"}, follow_redirects=False
    )
    assert set_to_pending.status_code == 303
    assert pages_naming(app_conn, CT) == []
    assert "/checked" in pages_naming(app_conn, SECOND)
    admin_client.post(f"/trials/{checked[CT]}/show")
    assert pages_naming(app_conn, CT) == before


def test_its_own_address_says_only_that_it_is_being_reviewed(app_conn, checked, admin_client):
    visitor = TestClient(web.app)
    run_id = overview.trial_judgements(app_conn, checked[CT])[0].run_id
    admin_client.post(f"/trials/{checked[CT]}/pending", data={"note": "a secret staff note"})
    for path in (f"/trials/{checked[CT]}", f"/trials/{checked[CT]}?run={run_id}"):
        page = visitor.get(path)
        assert page.status_code == 200 and page.headers["x-robots-tag"] == "noindex"
        assert "This trial is being reviewed" in page.text
        for hidden in ("%", "not reported", "Acme", "a secret staff note", "admin@test.example", "/files/"):
            assert hidden not in page.text.split("<main")[1].split("</main>")[0], hidden
    # a run that judged only this trial has nothing to show; staff still see it all
    assert visitor.get(f"/runs/{run_id}").status_code == 404
    staff = admin_client.get(f"/trials/{checked[CT]}").text
    assert "hidden from the public since" in staff and "a secret staff note" in staff and "set to pending" in staff
    assert ">pending</span>" in admin_client.get("/trials").text


def test_the_numbers_and_averages_leave_it_out(app_conn, checked, admin_client):
    admin_client.post(f"/trials/{checked[CT]}/pending")
    assert reports_db.totals(app_conn, SET).total == 1
    assert reports_db.totals(app_conn, SET, country="Spain").total == 0
    assert reports_db.sponsors(app_conn, SET)[0].total == 1
    assert items_db.trial_count(app_conn, SET) == 1
    assert overview.published_trial_count(app_conn, SET) == 1
    assert overview.published_trial_countries(app_conn, SET) == ["Belgium"]
    together = numbers_db.trial_numbers(app_conn, SET)[-1]
    assert (together.trials, together.checked) == (1, 1)


def test_its_documents_are_closed_unless_a_trial_still_shown_has_them_too(app_conn, checked, admin_client):
    visitor = TestClient(web.app)
    sha = overview.trial_documents(app_conn, checked[CT])[0].sha256
    paths = (f"/files/{sha.hex()}", f"/files/{sha.hex()}/raw")
    # the two trials' fake documents are one file
    admin_client.post(f"/trials/{checked[CT]}/pending")
    for path in paths:
        assert visitor.get(path).status_code == 200
    admin_client.post(f"/trials/{checked[SECOND]}/pending")
    for path in paths:
        assert visitor.get(path).status_code == 404
        assert admin_client.get(path).status_code == 200


def test_a_recruiting_trial_is_not_found_while_pending(app_conn, recruiting, admin_client):
    visitor = TestClient(web.app)
    assert RECRUITING in visitor.get("/find?q=diabetes").text and search_db.recruiting_count(app_conn) == 1
    admin_client.post(f"/trials/{recruiting}/pending")
    assert RECRUITING not in visitor.get("/find?q=diabetes").text and search_db.recruiting_count(app_conn) == 0
    page = visitor.get(f"/trials/{recruiting}").text
    assert "This trial is being reviewed" in page and "Who can join" not in page
    # hidden, but still kept up to date
    assert search_db.recruiting_trials(app_conn) == [recruiting]


def test_a_new_check_updates_a_pending_trial_and_does_not_show_it(app_conn, checked, admin_client):
    admin_client.post(f"/trials/{checked[CT]}/pending")
    run_id = judged_items(app_conn, checked[CT], quote="24 participants were randomised")
    assert overview.trial_judgements(app_conn, checked[CT])[0].run_id == run_id
    assert pages_naming(app_conn, CT) == []


def test_only_an_admin_sets_and_ends_it(app_conn, checked):
    moderator = signed_in_client(app_conn, "moderator")
    visitor = TestClient(web.app)
    path = f"/trials/{checked[CT]}"
    for action in ("pending", "show"):
        assert moderator.post(f"{path}/{action}").status_code == 403
        assert visitor.post(f"{path}/{action}").status_code == 401
    assert "Set to pending" not in moderator.get(path).text
    core.act_as(app_conn, "test-person")
    assert core.set_pending(app_conn, checked[CT], None) and not core.set_pending(app_conn, checked[CT], None)
    page = moderator.get(path).text
    assert "hidden from the public since" in page and "Show it again" not in page
    assert core.show_again(app_conn, checked[CT]) and not core.show_again(app_conn, checked[CT])

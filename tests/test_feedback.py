"""Reports of incorrect data (ADR-014): the form on a public trial page, what it refuses, the admins' page, and
that a visitor's personal data is read by admins only, leaks nowhere and is deleted."""

import logging
import re
import secrets
import time

import pytest
from conftest import signed_in_client
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from test_evidence import CT, seed
from test_publication import judged

from trialwatch import telemetry
from trialwatch.db import core, overview
from trialwatch.db import feedback as feedback_db
from trialwatch.feedback import question
from trialwatch.feedback import routes as feedback_routes
from trialwatch.jobs import worker
from trialwatch.web import app as web
from trialwatch.web import visitor

PERSONAL = ("ada@analytical.example", "D2 is on page 14")


@pytest.fixture
def site(app_conn, monkeypatch):
    """The site with a contact for the privacy page, and nobody's reports counted yet."""
    monkeypatch.setenv("TRIALWATCH_PRIVACY_NAME", "Test Owner")
    monkeypatch.setenv("TRIALWATCH_PRIVACY_EMAIL", "privacy@test.example")
    monkeypatch.setattr(feedback_routes, "report_throttle", feedback_routes.ReportThrottle())
    return TestClient(web.app)


@pytest.fixture
def trial(app_conn):
    trial_id = seed(app_conn)
    judged(app_conn, trial_id)
    return trial_id


def answered(seconds_ago=60):
    """A form's token made this long ago, with the right answer (11)."""
    opened = int(time.time()) - seconds_ago
    nonce = secrets.token_hex(8)
    return {"token": f"{opened}.{nonce}.{question._signature(opened, nonce, 11)}", "answer": "11"}


def filled(**changes):
    fields = {
        "email": "ada@analytical.example",
        "message": "Item D2 is on page 14\nof the summary.",
        "website": "",
        **answered(),
    }
    fields.update(changes)
    return fields


def send(client, trial, **changes):
    return client.post(f"/trials/{trial}/report", data=filled(**changes), follow_redirects=False)


def stored(conn):
    return feedback_db.reports(conn, True, 0, 100)


def test_a_visitor_reports_a_trial_with_the_result_shown(app_conn, site, trial):
    page = site.get(f"/trials/{trial}").text
    run_id = overview.trial_judgements(app_conn, trial)[0].run_id
    assert f'href="/trials/{trial}/report?run={run_id}"' in page
    opened = site.get(f"/trials/{trial}/report?run={run_id}").text
    assert f'name="run" value="{run_id}"' in opened and 'href="/privacy"' in opened
    answer = send(site, trial, run=str(run_id))
    assert (answer.status_code, answer.headers["location"]) == (303, f"/trials/{trial}/report/sent")
    assert "Thank you" in site.get(answer.headers["location"]).text
    [report] = stored(app_conn)
    assert (report.trial_id, report.run_id, report.trial, report.status) == (trial, run_id, CT, "open")
    assert report.email == "ada@analytical.example"
    assert report.message == "Item D2 is on page 14\nof the summary."
    # a report alone hides nothing
    assert overview.trial_row(app_conn, trial, "annex-iv").pending_at is None
    assert site.get(f"/trials/{trial}").status_code == 200


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"email": "ada"}, "Please give a valid email address, or none."),
        ({"email": "a@b.example, c@d.example"}, "Please give a valid email address, or none."),
        ({"message": "wrong"}, "Please say what is incorrect."),
        ({"message": "x" * 5001}, "at most 5000 characters"),
        ({"email": f"{'x' * 250}@b.example"}, "Please give a valid email address, or none."),
        ({"email": "ann@example.org?bcc=other%40example.org"}, "Please give a valid email address, or none."),
        ({"answer": "12"}, "was not right"),
    ],
)
def test_a_report_that_is_not_right_comes_back_with_what_was_typed(app_conn, site, trial, changes, message):
    answer = send(site, trial, **changes)
    assert answer.status_code == 400 and message in answer.text
    assert "of the summary" in answer.text or "message" in changes
    assert answer.headers["cache-control"] == "no-store"
    assert stored(app_conn) == []


def test_only_the_message_is_required(app_conn, site, trial, admin_client):
    assert send(site, trial, email=" ").status_code == 303
    [report] = stored(app_conn)
    assert report.email is None
    page = admin_client.get("/admin/reports").text
    assert "no email given" in page and "None" not in page.split("<main")[1]
    # deleting one report without an email leaves the others without one
    send(site, trial, email="")
    admin_client.post(f"/admin/reports/{report.id}/erase")
    assert len(stored(app_conn)) == 1


def test_what_is_typed_is_shown_as_text(app_conn, site, trial, admin_client):
    assert send(site, trial, message="<script>alert(1)</script>\x00 is wrong").status_code == 303
    [report] = stored(app_conn)
    assert "\x00" not in report.message
    page = admin_client.get("/admin/reports").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


def test_programs_and_floods_are_kept_out(app_conn, site, trial, monkeypatch):
    # a program fills in the field people don't see: it is told nothing
    assert send(site, trial, website="https://spam.example").status_code == 303
    assert "very quick" in send(site, trial, **answered(seconds_ago=0)).text
    assert stored(app_conn) == []
    for _ in range(feedback_routes.ReportThrottle.FAILURES):
        assert send(site, trial).status_code == 303
    assert "Too many reports" in send(site, trial).text
    # from everybody together
    monkeypatch.setattr(feedback_routes, "report_throttle", feedback_routes.ReportThrottle())
    monkeypatch.setattr(feedback_routes, "SITE_LIMIT", feedback_routes.ReportThrottle.FAILURES)
    assert "Too many reports" in send(site, trial).text
    # another site's page can't send one
    refused = site.post(f"/trials/{trial}/report", data=filled(), headers={"origin": "https://evil.example"})
    assert refused.status_code == 403


def test_only_a_trial_the_public_sees_can_be_reported(app_conn, site, trial):
    unpublished = seed(app_conn, ct_number="1999-000000-00-08")
    for hidden in (unpublished, 999999):
        assert site.get(f"/trials/{hidden}/report").status_code == 404
        assert send(site, hidden).status_code == 404
    core.act_as(app_conn, "test-person")
    core.set_pending(app_conn, trial, None)
    assert site.get(f"/trials/{trial}/report").status_code == 404
    assert send(site, trial).status_code == 404
    assert stored(app_conn) == []


def test_without_a_contact_there_is_no_form(app_conn, trial, monkeypatch, admin_client):
    monkeypatch.delenv("TRIALWATCH_PRIVACY_NAME", raising=False)
    monkeypatch.setenv("TRIALWATCH_PRIVACY_EMAIL", "privacy@test.example")
    visitor = TestClient(web.app)
    page = visitor.get(f"/trials/{trial}").text
    assert "Report incorrect data" not in page and 'href="/privacy"' not in page
    assert visitor.get(f"/trials/{trial}/report").status_code == 404
    assert send(visitor, trial).status_code == 404
    assert visitor.get("/privacy").status_code == 404
    assert "The form is off" in admin_client.get("/admin/reports").text


def test_the_privacy_page_names_who_answers_for_the_data(site):
    page = site.get("/privacy").text
    assert (
        "Cloudflare" in page and "Test Owner" in page and "mailto:privacy@test.example" in page and "12 months" in page
    )
    assert 'href="/privacy"' in site.get("/").text


def test_admins_handle_reports_and_nobody_else_reads_them(app_conn, site, trial, admin_client):
    send(site, trial)
    [report] = stored(app_conn)
    moderator = signed_in_client(app_conn, "moderator")
    for client, refused in ((moderator, 403), (site, 401)):
        assert client.get("/admin/reports").status_code == refused
        for action in ("close", "erase"):
            answer = client.post(f"/admin/reports/{report.id}/{action}", data={"outcome": "fixed"})
            assert answer.status_code == refused
    page = admin_client.get("/admin/reports").text
    for detail in PERSONAL:
        assert detail in page
    assert "User reports (1)" in page and "User reports" not in moderator.get("/").text
    # hide the trial from the report, and show it again from the same page
    answer = admin_client.post(
        f"/trials/{trial}/pending", data={"note": "looking", "back": "/admin/reports"}, follow_redirects=False
    )
    assert answer.headers["location"] == "/admin/reports"
    page = admin_client.get("/admin/reports").text
    assert "Hidden from the public now (1)" in page and "looking" in page
    admin_client.post(f"/trials/{trial}/show")
    assert admin_client.post(f"/admin/reports/{report.id}/close", data={"outcome": "open"}).status_code == 400
    admin_client.post(f"/admin/reports/{report.id}/close", data={"outcome": "fixed", "note": "page 14 it is"})
    assert "No open reports." in admin_client.get("/admin/reports").text
    closed = admin_client.get("/admin/reports?tab=closed").text
    assert "fixed" in closed and "page 14 it is" in closed and "admin@test.example" in closed


def test_a_persons_details_are_deleted_from_all_their_reports(app_conn, site, trial, admin_client):
    send(site, trial)
    send(site, trial, email="ADA@analytical.example")
    send(site, trial, email="grace@navy.example")
    first = stored(app_conn)[-1]
    admin_client.post(f"/admin/reports/{first.id}/erase")
    [left] = stored(app_conn)
    assert left.email == "grace@navy.example"
    erased = feedback_db.reports(app_conn, False, 0, 100)
    assert len(erased) == 2
    for report in erased:
        assert report.status == "details deleted" and report.erased_at is not None
        assert (report.email, report.message) == (None, None)
    assert "were deleted" in admin_client.get("/admin/reports?tab=closed").text


def test_the_worker_deletes_details_twelve_months_after_closing(app_conn, site, trial):
    for _ in range(3):
        send(site, trial)
    core.act_as(app_conn, "test-person")
    old, recent, still_open = stored(app_conn)
    for report, age in ((old, "13 months"), (recent, "11 months")):
        assert feedback_db.close(app_conn, report.id, "fixed", "wrote to Ada")
        app_conn.execute(
            "UPDATE feedback.trial_report SET closed_at = closed_at - %s::interval WHERE id = %s", (age, report.id)
        )
    worker.housekeeping(app_conn)
    kept = {}
    for report in stored(app_conn) + feedback_db.reports(app_conn, False, 0, 100):
        kept[report.id] = report
    assert (kept[old.id].email, kept[old.id].message, kept[old.id].note) == (None, None, None)
    assert kept[old.id].status == "fixed" and kept[old.id].trial_id == trial
    assert kept[recent.id].email is not None and kept[still_open.id].email is not None


def test_nothing_personal_reaches_the_audit_log_public_pages_or_logs(app_conn, site, trial, admin_client, caplog):
    caplog.set_level(logging.INFO)
    send(site, trial)
    [report] = stored(app_conn)
    admin_client.post(
        f"/admin/reports/{report.id}/close", data={"outcome": "fixed", "note": "wrote to ada@analytical.example"}
    )
    admin_client.post(f"/admin/reports/{report.id}/erase")
    audit = app_conn.execute(
        "SELECT string_agg(l::text, ' ') FROM core.audit_log l WHERE table_name = 'feedback.trial_report'"
    ).fetchone()[0]
    assert "fixed" in audit
    pages = site.get(f"/trials/{trial}").text + site.get("/checked").text
    for detail in PERSONAL:
        assert detail not in audit and detail not in pages and detail not in caplog.text, detail


def test_an_error_while_a_report_is_kept_is_logged_without_what_was_typed(app_conn, site, trial, monkeypatch, caplog):
    def fails(conn, report):
        raise RuntimeError(f"could not keep {report.email}")

    monkeypatch.setattr(feedback_db, "save", fails)
    client = TestClient(web.app, raise_server_exceptions=False)
    assert send(client, trial).status_code == 500
    assert "unhandled error" in caplog.text and "ada@analytical.example" not in caplog.text
    assert telemetry.is_private(f"/trials/{trial}/report") and telemetry.is_private("/admin/reports/3/close")
    assert not telemetry.is_private(f"/trials/{trial}")


def test_the_question_counts_once_with_the_right_answer_in_digits_or_words(monkeypatch):
    asked = question.ask()
    first, second = re.fullmatch(r"What is (\w+) plus (\w+)\?", asked.text).groups()
    total = question.NUMBERS.index(first) + question.NUMBERS.index(second)
    later = time.time() + 10
    monkeypatch.setattr(question.time, "time", lambda: later)
    assert question.problem(asked.token, question.NUMBERS[total].upper()) is None
    assert question.problem(asked.token, str(total)) is not None  # the same form sent again by a program
    # a wrong answer uses the form up too: no trying every answer
    tried = answered()["token"]
    assert "not right" in question.problem(tried, "12")
    assert question.problem(tried, "11") == "Please answer the new question."
    for token in ("", "a.b.c", "1.2", f"{'9' * 40}.x.y", asked.token.replace(".", ".é", 1), "1.x.é"):
        assert question.problem(token, "11") is not None
    old = answered(seconds_ago=question.MOST_SECONDS + 60)
    assert question.problem(old["token"], "11") == "Please answer the new question."


def test_the_tried_tokens_stay_few(monkeypatch):
    monkeypatch.setattr(question.UsedTokens, "MOST", 3)
    used = question.UsedTokens()
    for token in "abcde":
        assert used.first_use(token)
    assert len(used._until) == 3 and not used.first_use("e")


def test_an_address_is_forgotten_after_its_hour_without_another_report(monkeypatch):
    timers = []

    class Timer:
        def __init__(self, seconds, action):
            timers.append((seconds, action))

        def start(self):
            pass

    monkeypatch.setattr(feedback_routes.threading, "Timer", Timer)
    throttle = feedback_routes.ReportThrottle()
    assert throttle.try_counted(["203.0.113.7"]) and "203.0.113.7" in throttle._failures
    [(seconds, action)] = timers
    assert 60 * 60 < seconds < 61 * 60
    later = time.monotonic() + seconds
    monkeypatch.setattr(feedback_routes.time, "monotonic", lambda: later)
    action()
    assert throttle._failures == {}


def test_visitors_behind_cloudflare_have_a_limit_each_and_cannot_make_up_an_address(site, trial, monkeypatch):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    limit = feedback_routes.ReportThrottle.FAILURES

    def refused_of(headers_of_each):
        refused = 0
        for headers in headers_of_each:
            answer = site.post(f"/trials/{trial}/report", data=filled(), headers=headers, follow_redirects=False)
            if answer.status_code != 303:
                refused += 1
        return refused

    # different visitors through one Cloudflare server
    many = [{"x-forwarded-for": "172.70.1.1", "cf-connecting-ip": f"203.0.113.{i}"} for i in range(limit + 3)]
    assert refused_of(many) == 0
    # one visitor who writes another address at the start of X-Forwarded-For each time
    one = [
        {"x-forwarded-for": f"198.51.100.{i}, 203.0.113.99, 172.70.1.1", "cf-connecting-ip": "203.0.113.99"}
        for i in range(limit + 3)
    ]
    assert refused_of(one) == 3
    # one who reaches our proxy without Cloudflare and makes up its header
    direct = [{"x-forwarded-for": "192.0.2.50", "cf-connecting-ip": f"203.0.113.{i}"} for i in range(limit + 3)]
    assert refused_of(direct) == 3


@pytest.mark.parametrize(
    ("proxy", "headers", "address"),
    [
        ("*", {"x-forwarded-for": "2606:4700::1", "cf-connecting-ip": "2001:db8:1:2:3::4"}, "2001:db8:1:2::/64"),
        ("*", {"x-forwarded-for": "172.70.1.1", "cf-connecting-ip": "nonsense"}, "172.70.1.1"),
        ("*", {"x-forwarded-for": "172.70.1.1"}, "172.70.1.1"),
        ("*", {}, "127.0.0.1"),
        # no proxy of ours: every such header is the visitor's own
        ("", {"x-forwarded-for": "172.70.1.1", "cf-connecting-ip": "203.0.113.1"}, "127.0.0.1"),
    ],
)
def test_the_address_a_visitor_is_counted_by(monkeypatch, proxy, headers, address):
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", proxy)
    request = Request({"type": "http", "client": ("127.0.0.1", 1), "headers": Headers(headers).raw})
    assert visitor.network_address(request) == address

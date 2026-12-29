"""Who may do what (ADR-006): the action → role chart, signing in and out, and every route of the web
interface checked for anyone not signed in, a moderator and an admin."""

from datetime import timedelta
from types import SimpleNamespace

import psycopg
import pytest
from conftest import TEST_PASSWORD, signed_in_client
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from test_web import listed_only

from trialwatch.auth import accounts, actions, passwords, sessions
from trialwatch.db import auth as auth_db
from trialwatch.db import core
from trialwatch.web import app as web
from trialwatch.auth import routes as auth_routes
from trialwatch.web import deps
from trialwatch.db import jobs as jobs_db

CHANGING = ("POST", "PUT", "PATCH", "DELETE")
# The routes that need no action: signing in and out
# a visitor signs in, or reports incorrect data (limited: tests/test_feedback.py)
OPEN_POSTS = ("/login", "/logout", "/trials/{trial_id}/report")


# --- the chart -----------------------------------------------------------------------------------

def test_the_chart_gives_the_public_only_published_results_and_recruiting_trials():
    """Anyone not signed in sees the home page, the sign-in page, what view.published opens (a trial
    with a published judgement and how its evidence was collected) and what view.recruiting opens (the
    patient search and the pages of trials that recruit now, ADR-008). Nothing else."""
    public = ("view.published", "view.recruiting")
    for action in actions.ACTIONS:
        assert actions.allowed(None, action.name) == (action.name in public), action.name


def test_an_admin_may_do_everything_and_a_moderator_curates():
    admin_only = ["check.run", "source.sync", "source.register", "source.configure", "job.stop.any", "job.retry",
                  "schedule.edit", "spend.cap.set", "user.manage", "ops.view",
                  "trial.pending.set", "report.handle", "company.manage"]
    for action in actions.ACTIONS:
        assert actions.allowed("admin", action.name), action.name
        if action.name in admin_only:
            assert not actions.allowed("moderator", action.name), action.name
        else:
            assert actions.allowed("moderator", action.name), action.name


def test_an_unknown_action_is_a_mistake_not_a_refusal():
    with pytest.raises(KeyError):
        actions.allowed("admin", "trial.delete")
    with pytest.raises(KeyError):
        deps.Requires("no.such.action")


def guards_of(route: APIRoute) -> list[deps.Requires]:
    found = []
    for dependency in route.dependant.dependencies:
        if isinstance(dependency.call, deps.Requires):
            found.append(dependency.call)
    return found


def test_every_route_that_changes_something_names_its_action():
    unguarded = []
    for route in web.app.routes:
        if not isinstance(route, APIRoute):
            continue
        changes = False
        for method in route.methods:
            if method in CHANGING:
                changes = True
        if changes and route.path not in OPEN_POSTS and not guards_of(route):
            unguarded.append(route.path)
    assert unguarded == []


# --- signing in ----------------------------------------------------------------------------------

def add(conn, email, role):
    core.act_as(conn, "test-setup")
    auth_db.add_user(conn, email, passwords.hashed(TEST_PASSWORD), role)


def test_signing_in_needs_the_right_password_and_an_enabled_user(app_conn):
    add(app_conn, "mona@test.example", "moderator")
    assert sessions.sign_in(app_conn, "mona@test.example", "wrong password!") is None
    assert sessions.sign_in(app_conn, "nobody", TEST_PASSWORD) is None
    token = sessions.sign_in(app_conn, " Mona@Test.Example ", TEST_PASSWORD)
    assert sessions.user_of(app_conn, token).email == "mona@test.example"
    # only the token's hash is stored
    stored = app_conn.execute("SELECT token_sha256 FROM auth.session").fetchall()
    assert stored == [(sessions.token_hash(token),)]
    auth_db.set_disabled(app_conn, "mona@test.example", True)
    assert sessions.user_of(app_conn, token) is None
    assert sessions.sign_in(app_conn, "mona@test.example", TEST_PASSWORD) is None


def test_a_session_ends_at_sign_out_after_idling_and_on_a_role_change(app_conn, monkeypatch):
    add(app_conn, "mona@test.example", "moderator")
    token = sessions.sign_in(app_conn, "mona@test.example", TEST_PASSWORD)
    sessions.sign_out(app_conn, token)
    assert sessions.user_of(app_conn, token) is None

    token = sessions.sign_in(app_conn, "mona@test.example", TEST_PASSWORD)
    monkeypatch.setattr(sessions, "now", LaterBy(sessions.IDLE + timedelta(minutes=1)))
    assert sessions.user_of(app_conn, token) is None
    monkeypatch.undo()

    token = sessions.sign_in(app_conn, "mona@test.example", TEST_PASSWORD)
    auth_db.set_role(app_conn, "mona@test.example", "admin")
    auth_db.drop_sessions_of(app_conn, "mona@test.example")
    assert sessions.user_of(app_conn, token) is None


class LaterBy:
    """A stand-in for sessions.now: the time `delay` from now."""

    def __init__(self, delay: timedelta) -> None:
        self.moment = sessions.now() + delay

    def __call__(self):
        return self.moment


def test_the_sign_in_page_sets_a_cookie_and_goes_only_to_our_pages(app_conn):
    add(app_conn, "mona@test.example", "moderator")
    client = TestClient(web.app)
    wrong = client.post("/login", data={"email": "mona@test.example", "password": "nope-nope-nope"}, follow_redirects=False)
    assert "wrong email or password" in wrong.headers["location"].replace("%20", " ")
    right = client.post("/login", data={"email": "mona@test.example", "password": TEST_PASSWORD, "next": "//evil.example/"},
                        follow_redirects=False)
    assert (right.status_code, right.headers["location"]) == (303, "/")
    cookie = right.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert "mona@test.example" in client.get("/").text
    assert client.post("/logout", follow_redirects=False).status_code == 303
    assert sessions.COOKIE not in client.cookies


def test_too_many_wrong_passwords_block_sign_in_for_a_while(app_conn, monkeypatch):
    add(app_conn, "mona@test.example", "moderator")
    monkeypatch.setattr(auth_routes, "login_throttle", auth_routes.LoginThrottle())
    client = TestClient(web.app)
    for attempt in range(auth_routes.LoginThrottle.FAILURES):
        client.post("/login", data={"email": "mona@test.example", "password": f"wrong-{attempt}-xxxxx"})
    blocked = client.post("/login", data={"email": "mona@test.example", "password": TEST_PASSWORD}, follow_redirects=False)
    assert "too many wrong tries" in blocked.headers["location"].replace("%20", " ")


# --- every route, for each role ------------------------------------------------------------------

def post_as(client, path, data=None):
    return client.post(path, data=data, follow_redirects=False)


def test_the_public_sees_only_published_results_and_may_not_act(app_conn):
    trial_id = listed_only(app_conn)
    client = TestClient(web.app)
    for path in ("/", "/login"):
        assert client.get(path).status_code == 200, path
    for path in ("/trials", "/sponsors", "/sources", "/sources/ctis", "/gold"):
        assert client.get(path).status_code == 401, path
    # a trial without a published result is not there for the public
    assert client.get(f"/trials/{trial_id}").status_code == 404
    for path in ("/prompts", "/requirements"):
        assert client.get(path).status_code == 200, path
    # a browser is sent to sign in, and back to the page afterwards
    page = client.get("/trials/new", headers={"accept": "text/html"}, follow_redirects=False)
    assert (page.status_code, page.headers["location"]) == (303, "/login?next=/trials/new")
    # anything else (curl, a script) is refused
    for path, data in (("/jobs", {"step": "evidence", "dry_run": "true"}), ("/trials/new", {"title": "x"}),
                       (f"/trials/{trial_id}/sponsors", {"name": "x"}), ("/sources", {"adapter": "manual"}),
                       ("/sources/ctis/config", {"config": "{}"}), ("/jobs/1/stop", None),
                       ("/admin/users", {"email": "x", "password": "y", "role": "admin"}),
                       (f"/trials/{trial_id}/judgements/1/withdraw", {"note": "x"})):
        assert post_as(client, path, data).status_code == 401, path
    assert client.get("/jobs/1/progress").status_code == 401
    assert client.get("/admin/roles").status_code == 401


def test_a_moderator_curates_but_does_not_spend_or_configure(app_conn):
    trial_id = listed_only(app_conn)
    client = signed_in_client(app_conn, "moderator")
    # curating: allowed (each answers with its usual redirect)
    assert client.get("/trials/new").status_code == 200
    added = post_as(client, f"/trials/{trial_id}/sponsors", {"name": "Moderated Pharma"})
    assert added.status_code == 303
    dry = post_as(client, "/jobs", {"step": "evidence", "trial_ids": [str(trial_id)], "dry_run": "true",
                                    "back": f"/trials/{trial_id}"})
    assert dry.status_code == 303 and "error=not%20checked" in dry.headers["location"]
    # spending money, sources and users: refused
    assert post_as(client, "/jobs", {"step": "evidence", "trial_ids": [str(trial_id)]}).status_code == 403
    assert post_as(client, "/jobs", {"step": "list", "source": "ctis"}).status_code == 403
    assert post_as(client, "/sources", {"adapter": "manual"}).status_code == 403
    assert post_as(client, "/sources/ctis/config", {"config": "{}"}).status_code == 403
    assert client.get("/admin/users").status_code == 403
    assert client.get("/admin/roles").status_code == 403
    assert post_as(client, "/admin/users", {"email": "x", "password": "y", "role": "admin"}).status_code == 403
    # the pages offer only what the role allows
    page = client.get(f"/trials/{trial_id}").text
    assert "Add sponsor" in page
    source = client.get("/sources/ctis").text
    assert "Save config" not in source and "Sync list" not in source


def test_stopping_a_job_someone_else_started_needs_an_admin(app_conn):
    moderator = signed_in_client(app_conn, "moderator", "mona@test.example")
    admin = signed_in_client(app_conn, "admin", "ada@test.example")
    core.act_as(app_conn, "ada@test.example")
    theirs = jobs_db.enqueue(app_conn, "transfer", {"source": "ctis", "keys": ["x"]}, max_attempts=1)
    core.act_as(app_conn, "mona@test.example")
    mine = jobs_db.enqueue(app_conn, "transfer", {"source": "ctis", "keys": ["x"]}, max_attempts=1)
    assert post_as(moderator, f"/jobs/{theirs}/stop").status_code == 403
    assert post_as(moderator, f"/jobs/{mine}/stop").status_code == 303
    assert jobs_db.job(app_conn, mine).status == "cancelled"
    assert post_as(admin, f"/jobs/{theirs}/stop").status_code == 303
    assert jobs_db.job(app_conn, theirs).status == "cancelled"
    # trying it again is an admin's
    assert post_as(moderator, f"/jobs/{mine}/retry").status_code == 403
    assert post_as(admin, f"/jobs/{mine}/retry").status_code == 303
    assert jobs_db.job(app_conn, mine).status == "queued"


def test_an_admin_manages_users_and_the_last_admin_stays(app_conn):
    admin = signed_in_client(app_conn, "admin", "ada@test.example")
    assert "user.manage" in admin.get("/admin/roles").text
    added = post_as(admin, "/admin/users", {"email": "mona@test.example", "password": TEST_PASSWORD, "role": "moderator"})
    assert added.headers["location"] == "/admin/users"
    short = post_as(admin, "/admin/users", {"email": "max@test.example", "password": "short", "role": "moderator"})
    assert "at least" in short.headers["location"].replace("%20", " ")
    assert auth_db.user_by_email(app_conn, "mona@test.example").role == "moderator"
    demoted = post_as(admin, "/admin/users/ada@test.example/role", {"role": "moderator"})
    assert "last admin" in demoted.headers["location"].replace("%20", " ")
    disabled = post_as(admin, "/admin/users/ada@test.example/disable")
    assert "last admin" in disabled.headers["location"].replace("%20", " ")
    assert post_as(admin, "/admin/users/mona@test.example/disable").headers["location"] == "/admin/users"
    assert auth_db.user_by_email(app_conn, "mona@test.example").disabled_at is not None


class RecordingConnect:
    """db.connect that notes which actor each connection was asked for."""

    def __init__(self, connect) -> None:
        self.connect = connect
        self.actors = []

    def __call__(self, actor=None, actor_kind="person"):
        self.actors.append(actor)
        return self.connect(actor, actor_kind)


def test_changes_are_recorded_as_the_signed_in_person(app_conn, monkeypatch):
    trial_id = listed_only(app_conn)
    client = signed_in_client(app_conn, "moderator", "mona@test.example")
    # the tests' connection keeps one actor; the route asks for the signed-in person's
    recording = RecordingConnect(web.db.connect)
    monkeypatch.setattr(web.db, "connect", recording)
    post_as(client, f"/trials/{trial_id}/sponsors", {"name": "Audited Pharma"})
    assert "mona@test.example" in recording.actors
    # a user's role changes are in the audit log, without the password hash
    row = app_conn.execute(
        "SELECT new_row FROM core.audit_log WHERE table_name = 'auth.app_user' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row[0]["email"] == "mona@test.example" and "password_hash" not in row[0]


# --- the admin seeded from the environment -------------------------------------------------------

SEED = {accounts.ADMIN_EMAIL: " Admin@Test.Example ", accounts.ADMIN_PASSWORD: TEST_PASSWORD}


def test_the_seeded_admin_is_added_once_and_never_changed(app_conn):
    core.act_as(app_conn, accounts.SEED_ACTOR, "process")
    assert accounts.seed_admin(app_conn, SEED) == "admin@test.example"
    assert auth_db.user_by_email(app_conn, "admin@test.example").role == "admin"
    assert sessions.sign_in(app_conn, "admin@test.example", TEST_PASSWORD) is not None
    # a later start with another password leaves the user as they are
    changed = {accounts.ADMIN_EMAIL: "admin@test.example", accounts.ADMIN_PASSWORD: "another-password-2"}
    assert accounts.seed_admin(app_conn, changed) is None
    assert sessions.sign_in(app_conn, "admin@test.example", "another-password-2") is None


def test_no_seed_settings_add_nobody_and_half_or_bad_ones_stop_the_start(app_conn):
    assert accounts.seed_admin(app_conn, {}) is None
    for settings in ({accounts.ADMIN_EMAIL: "admin@test.example"},
                     {accounts.ADMIN_PASSWORD: TEST_PASSWORD},
                     {accounts.ADMIN_EMAIL: "not-an-email", accounts.ADMIN_PASSWORD: TEST_PASSWORD},
                     {accounts.ADMIN_EMAIL: "admin@test.example", accounts.ADMIN_PASSWORD: "short"}):
        with pytest.raises(accounts.SeedProblem):
            accounts.seed_admin(app_conn, settings)


def test_the_server_seeds_the_admin_when_it_starts(app_conn, monkeypatch):
    monkeypatch.setenv(accounts.ADMIN_EMAIL, "starter@test.example")
    monkeypatch.setenv(accounts.ADMIN_PASSWORD, TEST_PASSWORD)
    # the tests' shared connection ignores the actor db.connect is asked for, so it is set here
    core.act_as(app_conn, accounts.SEED_ACTOR, "process")
    # entering the client runs the app's start-up
    with TestClient(web.app):
        pass
    assert auth_db.user_by_email(app_conn, "starter@test.example").role == "admin"


def test_users_are_added_by_email_only(app_conn):
    admin = signed_in_client(app_conn, "admin", "ada@test.example")
    refused = post_as(admin, "/admin/users", {"email": "mona", "password": TEST_PASSWORD, "role": "moderator"})
    assert "not an email address" in refused.headers["location"].replace("%20", " ")
    assert auth_db.user_by_email(app_conn, "mona") is None


# --- Grafana: signed in through TrialWatch, for admins ---------------------------------------------

def test_grafana_opens_for_admins_only_through_trialwatchs_sign_in(app_conn):
    public = TestClient(web.app)
    # a browser not signed in signs in first, then comes back to the Grafana page it wanted
    page = public.get("/auth/grafana", headers={"accept": "text/html", "x-forwarded-uri": "/grafana/d/x?from=now-1h"},
                      follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"] == "/login?next=/grafana/d/x%3Ffrom%3Dnow-1h"
    # anything else not signed in, and another site's address, get nowhere
    assert public.get("/auth/grafana").status_code == 401
    elsewhere = public.get("/auth/grafana", headers={"accept": "text/html", "x-forwarded-uri": "//evil.example/"},
                           follow_redirects=False)
    assert elsewhere.headers["location"] == "/login?next=/grafana/"
    moderator = signed_in_client(app_conn, "moderator")
    assert moderator.get("/auth/grafana").status_code == 403
    admin = signed_in_client(app_conn, "admin")
    allowed = admin.get("/auth/grafana")
    assert allowed.status_code == 200 and allowed.headers["x-webauth-user"] == "admin@test.example"
    assert "x-webauth-user" not in moderator.get("/auth/grafana").headers
    # the menu links the health page for admins only, and it links Grafana (served on a server of our own)
    assert '<a href="/admin/health"' in admin.get("/admin/jobs").text
    assert '<a href="/admin/health"' not in moderator.get("/admin/jobs").text
    assert '<a href="/grafana/"' in admin.get("/admin/health").text
    assert moderator.get("/admin/health").status_code == 403


def test_grafana_reads_the_report_views_and_nothing_else(conn):
    conn.execute("SET ROLE grafana_ro")
    try:
        assert conn.execute("SELECT count(*) FROM report.jobs").fetchone()[0] >= 0
        assert conn.execute("SELECT count(*) FROM report.spend").fetchone()[0] >= 0
        for table in ("auth.app_user", "auth.session", "core.llm_call", "core.file", "checks.judgement"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute(f"SELECT 1 FROM {table} LIMIT 1")
    finally:
        conn.execute("RESET ROLE")



def test_the_login_throttle_counts_tries_before_checking_them_and_forgets_quiet_names():
    throttle = auth_routes.LoginThrottle()
    keys = ["user:mona@test.example", "address:203.0.113.7"]
    # tries sent at once each count before any password is checked: the sixth is refused
    for attempt in range(auth_routes.LoginThrottle.FAILURES):
        assert throttle.try_counted(keys)
    assert not throttle.try_counted(keys)
    # a refused try adds nothing, and a name with no recent try is not kept
    assert not throttle.try_counted(["user:someone@else.example", "address:203.0.113.7"])
    assert "user:someone@else.example" not in throttle._failures
    throttle.succeeded(keys)
    assert throttle.try_counted(keys)


def test_a_huge_or_nul_email_is_refused_quietly(app_conn, monkeypatch):
    monkeypatch.setattr(auth_routes, "login_throttle", auth_routes.LoginThrottle())
    client = TestClient(web.app)
    for email in ("a\x00b@test.example", "x" * 100_000):
        refused = client.post("/login", data={"email": email, "password": "wrong-password-x"}, follow_redirects=False)
        assert refused.status_code == 303 and "wrong email or password" in refused.headers["location"].replace("%20", " ")
    longest = auth_routes.throttle_keys(SimpleNamespace(client=None), "x" * 100_000)[0]
    assert len(longest) <= len("user:") + accounts.LONGEST_EMAIL + 1


def test_every_redirect_goes_only_to_a_path_on_this_site():
    from trialwatch.web import deps

    for kept in ("/", "/jobs/12", "/trials/3?run=4#sponsors", "/login?next=%2Fgold"):
        assert deps.local_path(kept) == kept
        assert deps.see_other(kept).headers["location"] == kept
    for elsewhere in ("//evil.example/", "https://evil.example/", "/\\/evil.example", "\\\\evil.example", "evil",
                      "javascript:alert(1)", ""):
        assert deps.local_path(elsewhere) == "/", elsewhere
    # a backslash goes (a browser may read it as a slash): what is left is a path on this site
    assert deps.local_path("/\\evil.example") == "/evil.example"
    assert deps.with_error("//evil.example", "no").headers["location"] == "/"


def test_an_email_is_a_name_and_a_dotted_domain_and_checking_a_long_text_stays_quick():
    import time

    assert accounts.email_problem("mona@test.example") is None
    assert accounts.email_problem("mona.lisa+x@mail.test.example") is None
    for wrong in ("mona", "mona@test", "mona@test.", "mona@.example", "mona@test..example", "a@b@c.d", "m ona@t.ex"):
        assert accounts.email_problem(wrong) is not None, wrong
    # what made a pattern slow: many repetitions of a character more than one part could take
    started = time.monotonic()
    assert not accounts.is_email("!" * 100_000)
    assert not accounts.is_email("a@" + "b." * 50_000 + "@")
    assert time.monotonic() - started < 0.5

"""How long each page of the web interface takes, and how many queries it sends, against a database you name:
for finding the slow pages on production-sized data (a restored backup), before and after a change.

    DATABASE_URL=postgresql://...  uv run python tools/page_timings.py [--repeat 3] [--out timings.md]

It runs the interface in this process (no server), opens every page as the public and as a signed-in admin
(a user it adds to that database: never point it at production), with ids picked from the data (the sponsor
and country with the most checked trials, the newest run and job, ...), and prints a Markdown table: the
median time of `--repeat` views, the status, and the queries. A page slower than `--slow` seconds is marked.
"""

import argparse
import os
import secrets
import statistics
import sys
import time
from urllib.parse import quote

import psycopg

QUERIES = [0]
# Statements a page doesn't ask for, sent while one of these runs: the pool checking and resetting a connection,
# and db.connect saying who writes. Not counted, so the column is the page's own SQL.
PLUMBING = [0]


def count_queries() -> None:
    """Count every statement psycopg sends for a page (Connection.execute goes through Cursor.execute), but
    those of borrowing a connection. Call it before the pool opens: it takes the reset and check then."""
    from psycopg_pool import ConnectionPool

    from trialwatch import db
    from trialwatch.db import core

    execute = psycopg.Cursor.execute

    def counted(self, *args, **kwargs):
        if not PLUMBING[0]:
            QUERIES[0] += 1
        return execute(self, *args, **kwargs)

    def uncounted(function):
        def call(*args, **kwargs):
            PLUMBING[0] += 1
            try:
                return function(*args, **kwargs)
            finally:
                PLUMBING[0] -= 1

        return call

    psycopg.Cursor.execute = counted
    db._reset_session = uncounted(db._reset_session)
    core.act_as = uncounted(core.act_as)
    ConnectionPool.check_connection = staticmethod(uncounted(ConnectionPool.check_connection))


def one(conn: psycopg.Connection, sql: str):
    row = conn.execute(sql).fetchone()
    return None if row is None else row[0]


def sample_ids(conn: psycopg.Connection) -> dict:
    """The ids a page address needs, chosen so the page has the most to show."""
    return {
        "sponsor": one(
            conn,
            "SELECT s.organisation_id FROM core.trial_sponsor s JOIN checks.judgement_current jc ON jc.trial_id = s.trial_id "
            "WHERE s.is_primary AND s.removed_at IS NULL GROUP BY 1 ORDER BY count(*) DESC LIMIT 1",
        ),
        "any_sponsor": one(
            conn,
            "SELECT organisation_id FROM core.trial_sponsor GROUP BY 1 ORDER BY count(*) DESC LIMIT 1",
        ),
        "country": one(
            conn,
            "SELECT min(l.country) FROM core.trial_location l JOIN checks.judgement_current jc ON jc.trial_id = l.trial_id "
            "GROUP BY lower(l.country) ORDER BY count(DISTINCT l.trial_id) DESC LIMIT 1",
        ),
        "checked_trial": one(conn, "SELECT trial_id FROM checks.judgement_current ORDER BY published_at DESC LIMIT 1"),
        "trial": one(conn, "SELECT id FROM core.trial WHERE merged_into IS NULL ORDER BY id DESC LIMIT 1"),
        "run": one(conn, "SELECT run_id FROM checks.judgement GROUP BY 1 ORDER BY count(*) DESC LIMIT 1"),
        "job": one(conn, "SELECT job_id FROM jobs.job_line GROUP BY 1 ORDER BY count(*) DESC LIMIT 1"),
        "source": one(conn, "SELECT code FROM core.source ORDER BY id LIMIT 1"),
        "file": one(conn, "SELECT encode(file_sha256, 'hex') FROM checks.answer WHERE file_sha256 IS NOT NULL LIMIT 1"),
    }


def pages(ids: dict) -> list[tuple[str, bool]]:
    """Each page address, and whether the public may open it (else only staff)."""
    country = quote(ids["country"] or "Spain", safe="")
    return [
        ("/", True),
        ("/checked", True),
        ("/faq", True),
        ("/find", True),
        ("/find?q=breast+cancer", True),
        ("/reports/countries", True),
        (f"/reports/countries/{country}", True),
        ("/reports/sponsors", True),
        (f"/reports/sponsors/{ids['sponsor']}", True),
        (f"/reports/sponsors/{ids['sponsor']}?country={country}", True),
        (f"/trials/{ids['checked_trial']}", True),
        ("/prompts", True),
        ("/requirements", True),
        (f"/runs/{ids['run']}", True),
        ("/comparison", True),
        (f"/files/{ids['file']}", True),
        ("/", False),
        ("/trials", False),
        ("/trials?evidence=missing", False),
        (f"/trials/{ids['trial']}", False),
        (f"/trials/{ids['checked_trial']}", False),
        ("/trials/new", False),
        ("/sponsors", False),
        (f"/sponsors/{ids['any_sponsor']}", False),
        ("/sources", False),
        (f"/sources/{ids['source']}", False),
        ("/gold", False),
        (f"/jobs/{ids['job']}", False),
        (f"/jobs/{ids['job']}?problems=true", False),
        (f"/jobs/{ids['job']}/progress", False),
        ("/admin/jobs", False),
        ("/admin/spend", False),
        ("/admin/users", False),
        ("/admin/roles", False),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--slow", type=float, default=1.0, help="seconds past which a page is marked slow")
    parser.add_argument("--out", help="also write the table to this file")
    args = parser.parse_args()
    if not os.environ.get("DATABASE_URL"):
        print("set DATABASE_URL to the database to time pages against", file=sys.stderr)
        return 2

    from trialwatch import db
    from trialwatch.auth import passwords, sessions
    from trialwatch.db import auth as auth_db

    # a new password each time, never one written down anywhere, and the user disabled again at the end: a
    # database this ran against keeps no admin anyone could sign in as
    email, password = "page-timings@test.example", secrets.token_urlsafe(32)
    with db.connect(actor="page-timings") as conn:
        if auth_db.user_by_email(conn, email) is None:
            auth_db.add_user(conn, email, passwords.hashed(password), "admin")
        else:
            auth_db.set_password_hash(conn, email, passwords.hashed(password))
            auth_db.set_disabled(conn, email, False)
        token = sessions.sign_in(conn, email, password)
        ids = sample_ids(conn)
    try:
        return time_pages(args, ids, token)
    finally:
        with db.connect(actor="page-timings") as conn:
            auth_db.drop_sessions_of(conn, email)
            auth_db.set_disabled(conn, email, True)


def time_pages(args: argparse.Namespace, ids: dict, token: str) -> int:
    """Open every page, print the table (and write it to --out)."""
    from fastapi.testclient import TestClient

    from trialwatch.auth import sessions
    from trialwatch.web import app as web

    count_queries()

    lines = [f"Pages timed {time.strftime('%Y-%m-%d %H:%M')}, median of {args.repeat}; ids: {ids}", ""]
    lines += ["| page | as | status | ms | queries |", "|---|---|---|---:|---:|"]
    with TestClient(web.app) as public, TestClient(web.app) as staff:
        staff.cookies.set(sessions.COOKIE, token)
        for path, is_public in pages(ids):
            for client, who in ((public, "public"), (staff, "staff")):
                if who == "public" and not is_public:
                    continue
                if who == "staff" and is_public and path not in ("/",):
                    # a public page looks the same to staff, but for the few staff-only parts on trial pages
                    if not path.startswith("/trials/"):
                        continue
                took = []
                status = None
                queries = 0
                for _ in range(args.repeat):
                    QUERIES[0] = 0
                    started = time.monotonic()
                    response = client.get(path, follow_redirects=False)
                    took.append(time.monotonic() - started)
                    status = response.status_code
                    queries = QUERIES[0]
                median = statistics.median(took)
                mark = " **slow**" if median > args.slow else ""
                lines.append(f"| `{path}` | {who} | {status} | {median * 1000:,.0f}{mark} | {queries} |")
                print(lines[-1], flush=True)
    if args.out:
        with open(args.out, "w") as out:
            out.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

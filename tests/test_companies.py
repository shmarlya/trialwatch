"""Companies and their access keys (ADR-016): who may manage them, that a key is shown once and never stored, and the
address that gives the companies' server the keys that work."""

import hashlib
import re

import pytest
from conftest import signed_in_client
from fastapi.testclient import TestClient

from trialwatch.db import companies as companies_db
from trialwatch.web import app as web

SECRET = "s" * 32
KEY = re.compile(r"twb_[A-Za-z0-9_-]{43}")


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("TRIALWATCH_COMPANY_KEYS_SECRET", SECRET)


def post(client, path, **fields):
    return client.post(path, data=fields, follow_redirects=False)


def added(client, name="Acme Pharma"):
    """Adds the company, and gives the key its page showed."""
    page = post(client, "/admin/companies", name=name)
    assert page.status_code == 200
    [key] = KEY.findall(page.text)
    return key


def asked(headers=None):
    """What the companies' server gets."""
    if headers is None:
        headers = {"Authorization": f"Bearer {SECRET}"}
    return TestClient(web.app).get("/api/company-keys", headers=headers)


def working():
    """The keys the server lets through: company -> SHA-256."""
    keys = {}
    for entry in asked().json()["keys"]:
        keys[entry["company"]] = entry["key_sha256"]
    return keys


def sha256(key):
    return hashlib.sha256(key.encode()).hexdigest()


def error_of(answer):
    assert answer.status_code == 303
    return answer.headers["location"].replace("%20", " ")


def test_only_admins_manage_companies(app_conn):
    moderator = signed_in_client(app_conn, "moderator")
    for client, status_code in ((TestClient(web.app), 401), (moderator, 403)):
        assert client.get("/admin/companies").status_code == status_code
        assert post(client, "/admin/companies", name="Acme").status_code == status_code
        assert post(client, "/admin/companies/1/key").status_code == status_code
        assert post(client, "/admin/companies/1/revoke", key_id="1").status_code == status_code
    assert "/admin/companies" not in moderator.get("/").text
    assert companies_db.companies(app_conn) == []


def test_adding_a_company_shows_its_key_once(app_conn, admin_client):
    page = post(admin_client, "/admin/companies", name="  Acme Pharma ")
    assert page.headers["cache-control"] == "no-store"
    [key] = KEY.findall(page.text)
    assert working() == {"Acme Pharma": sha256(key)}
    again = admin_client.get("/admin/companies").text
    assert "Acme Pharma" in again and KEY.search(again) is None
    # neither the key nor its hash is in the audit log
    rows = app_conn.execute("SELECT new_row::text FROM core.audit_log WHERE table_name LIKE 'companies.%'").fetchall()
    log = " ".join(row[0] for row in rows)
    assert len(rows) == 2 and "Acme Pharma" in log
    assert key not in log and sha256(key) not in log and "key_sha256" not in log


@pytest.mark.parametrize(
    ("name", "message"),
    [(" ", "needs a name"), ("x" * 101, "at most 100"), ("a\nb", "line breaks"), ("ACME pharma", "already")],
)
def test_a_name_that_is_not_right_adds_nothing(app_conn, admin_client, name, message):
    added(admin_client)
    assert message in error_of(post(admin_client, "/admin/companies", name=name))
    assert len(companies_db.companies(app_conn)) == 1


def test_a_name_is_shown_as_text(app_conn, admin_client):
    page = post(admin_client, "/admin/companies", name="<script>alert(1)</script>").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


def test_replacing_a_key_ends_the_old_one(app_conn, admin_client):
    old = added(admin_client)
    [company] = companies_db.companies(app_conn)
    replaced = post(admin_client, f"/admin/companies/{company.id}/key", replaces=str(company.key_id))
    [new] = KEY.findall(replaced.text)
    assert new != old and working() == {"Acme Pharma": sha256(new)}
    # the same form sent again (a reload, another admin's open page) must not end the key just given out
    again = post(admin_client, f"/admin/companies/{company.id}/key", replaces=str(company.key_id))
    assert "nothing was done" in error_of(again)
    assert "nothing was done" in error_of(post(admin_client, f"/admin/companies/{company.id}/key"))
    assert working() == {"Acme Pharma": sha256(new)}


def test_a_revoked_company_can_get_a_new_key(app_conn, admin_client):
    added(admin_client)
    [company] = companies_db.companies(app_conn)
    assert post(admin_client, f"/admin/companies/{company.id}/revoke", key_id=str(company.key_id)).status_code == 303
    assert working() == {}
    assert "revoked" in admin_client.get("/admin/companies").text
    assert "nothing was done" in error_of(
        post(admin_client, f"/admin/companies/{company.id}/revoke", key_id=str(company.key_id))
    )
    [key] = KEY.findall(post(admin_client, f"/admin/companies/{company.id}/key").text)
    assert working() == {"Acme Pharma": sha256(key)}


def test_a_key_is_ended_only_through_its_own_company(app_conn, admin_client):
    added(admin_client, "Acme")
    added(admin_client, "Beta")
    acme, beta = companies_db.companies(app_conn)
    assert "nothing was done" in error_of(
        post(admin_client, f"/admin/companies/{acme.id}/revoke", key_id=str(beta.key_id))
    )
    assert len(working()) == 2
    assert post(admin_client, "/admin/companies/999999/key").status_code == 404


def test_the_keys_are_given_only_for_the_secret(app_conn, admin_client, monkeypatch):
    added(admin_client)
    assert asked().headers["cache-control"] == "no-store"
    wrong = "x" * 32
    for headers in ({}, {"Authorization": f"Bearer {wrong}"}, {"Authorization": f"Basic {SECRET}"}):
        assert asked(headers).status_code == 401
    # signing in as an admin doesn't open it either
    assert admin_client.get("/api/company-keys").status_code == 401
    # no secret, or one that could be guessed: no address, and the page says what to do
    for setting in ("", "short"):
        monkeypatch.setenv("TRIALWATCH_COMPANY_KEYS_SECRET", setting)
        assert asked({"Authorization": f"Bearer {setting}"}).status_code == 404
        assert "TRIALWATCH_COMPANY_KEYS_SECRET" in admin_client.get("/admin/companies").text

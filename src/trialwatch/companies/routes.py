"""The admins' page of companies and their access keys, and the address the server that companies' programs connect
to asks for the keys that work (ADR-016). A key is shown once, on the page that answers its making: it is never
stored, put in an address or logged."""

import hashlib
import hmac
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse

from trialwatch import config, db
from trialwatch.db import auth as auth_db
from trialwatch.db import companies as companies_db
from trialwatch.web.deps import TEMPLATES, Requires, see_other, with_error

router = APIRouter()
PAGE = "/admin/companies"
LONGEST_NAME = 100
KEY_PREFIX = "twb_"
# Two admins, or a page sent again by the browser's reload: the form names a key that no longer works
CHANGED_MEANWHILE = "this company's key has changed since the page was opened: nothing was done"


def fingerprint(key: str) -> bytes:
    """A key's SHA-256. A key is long and random, so a plain hash is enough."""
    return hashlib.sha256(key.encode()).digest()


def new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def name_problem(name: str) -> str | None:
    if not name:
        return "a company needs a name"
    if len(name) > LONGEST_NAME:
        return f"a company's name has at most {LONGEST_NAME} characters"
    if not name.isprintable():
        return "a company's name can't hold line breaks or other control characters"
    return None


def companies_page(
    request: Request, error: str | None = None, made_for: str | None = None, key: str | None = None
) -> HTMLResponse:
    """The page; with `made_for` and `key` just after a key was made, the only time it is shown."""
    with db.connect_system() as conn:
        rows = companies_db.companies(conn)
    context = {
        "rows": rows,
        "error": error,
        "made_for": made_for,
        "key": key,
        "keys_can_be_asked_for": config.company_keys_secret() is not None,
        "longest_name": LONGEST_NAME,
        "shortest_secret": config.SHORTEST_KEYS_SECRET,
    }
    # never cached: it may show a key
    headers = {"Cache-Control": "no-store"}
    return TEMPLATES.TemplateResponse(request, "admin_companies.html", context, headers=headers)


@router.get("/admin/companies", response_class=HTMLResponse)
def show_companies(
    request: Request, error: str | None = None, user: auth_db.User = Depends(Requires("company.manage"))
) -> HTMLResponse:
    return companies_page(request, error=error)


@router.post("/admin/companies")
def add_company(
    request: Request, name: Annotated[str, Form()] = "", user: auth_db.User = Depends(Requires("company.manage"))
) -> Response:
    """Add a company with its first key, and show the key."""
    chosen = name.strip()
    problem = name_problem(chosen)
    if problem is not None:
        return with_error(PAGE, problem)
    key = new_key()
    with db.connect(actor=user.email) as conn:
        company_id = companies_db.add_company(conn, chosen)
        if company_id is None:
            return with_error(PAGE, f"there is a company named {chosen} already")
        companies_db.give_key(conn, company_id, fingerprint(key))
    return companies_page(request, made_for=chosen, key=key)


@router.post("/admin/companies/{company_id}/key")
def make_key(
    request: Request,
    company_id: int,
    replaces: Annotated[int | None, Form()] = None,
    user: auth_db.User = Depends(Requires("company.manage")),
) -> Response:
    """A new key for the company, and show it. `replaces`: the key that ends with this; None: it has none that works."""
    key = new_key()
    with db.connect(actor=user.email) as conn:
        name = companies_db.company_name(conn, company_id)
        if name is None:
            raise HTTPException(404, f"no company {company_id}")
        if not companies_db.give_key(conn, company_id, fingerprint(key), replaces):
            return with_error(PAGE, CHANGED_MEANWHILE)
    return companies_page(request, made_for=name, key=key)


@router.post("/admin/companies/{company_id}/revoke")
def revoke_key(
    company_id: int, key_id: Annotated[int, Form()], user: auth_db.User = Depends(Requires("company.manage"))
) -> Response:
    with db.connect(actor=user.email) as conn:
        if not companies_db.end_key(conn, company_id, key_id):
            return with_error(PAGE, CHANGED_MEANWHILE)
    return see_other(PAGE)


@router.get("/api/company-keys")
def company_keys(request: Request, response: Response) -> dict:
    """The keys that work, as SHA-256, each with its company: for our own server only, which sends the secret both
    know (config.company_keys_secret). No role of the chart opens it. Without the secret set there is no address."""
    secret = config.company_keys_secret()
    if secret is None:
        raise HTTPException(404, "Not Found")
    scheme, _, sent = request.headers.get("authorization", "").partition(" ")
    # compared as hashes: the time taken tells nothing about the secret
    if scheme.lower() != "bearer" or not hmac.compare_digest(fingerprint(sent.strip()), fingerprint(secret)):
        raise HTTPException(401, "the secret is missing or wrong", headers={"WWW-Authenticate": "Bearer"})
    response.headers["Cache-Control"] = "no-store"
    keys = []
    with db.connect_system() as conn:
        for working in companies_db.working_keys(conn):
            keys.append({"company": working.company, "key_sha256": working.key_sha256.hex()})
    return {"keys": keys}

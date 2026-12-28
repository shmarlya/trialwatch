"""Reporting incorrect data (ADR-014): the form a visitor opens from a trial's page, the page admins handle the
reports on, and the privacy page. The form and the privacy page exist only once the site names who answers for the
personal data (config.privacy_contact): without a name and an address nobody may be asked for theirs."""

import logging
import threading
import time
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from trialwatch import config, db
from trialwatch.auth.routes import LoginThrottle
from trialwatch.db import auth as auth_db
from trialwatch.db import feedback as feedback_db
from trialwatch.db import overview
from trialwatch.db import search as search_db
from trialwatch.feedback import form, question
from trialwatch.trials.routes import shown_judgement
from trialwatch.web.deps import TEMPLATES, Requires, default_settings, or_none, see_other
from trialwatch.web.visitor import network_address

router = APIRouter()
log = logging.getLogger("trialwatch.web")
REPORTS_PER_PAGE = 50
LAST_PAGE = 10_000
# Reports the whole site takes in an hour, whoever sends them: more is a program, not readers
SITE_LIMIT = 60


class ReportThrottle(LoginThrottle):
    """At most this many reports from one address in an hour. The address is kept in memory only, and forgotten
    when the hour is over, as the privacy page says: also when nobody sends another report."""

    FAILURES = 5
    WINDOW = 60 * 60

    def try_counted(self, keys: list[str]) -> bool:
        counted = super().try_counted(keys)
        if counted:
            timer = threading.Timer(self.WINDOW + 1, self.forget_old)
            timer.daemon = True
            timer.start()
        return counted

    def forget_old(self) -> None:
        with self._lock:
            self._sweep(time.monotonic())


report_throttle = ReportThrottle()


def needs_contact() -> config.PrivacyContact:
    contact = config.privacy_contact()
    if contact is None:
        raise HTTPException(404, "There is no page at this address.")
    return contact


def reported_page(conn: psycopg.Connection, trial_id: int, run: int | None) -> tuple[overview.TrialRow, int | None]:
    """The trial and the run whose result its public page shows (None: it shows none); 404 when the public has no
    page of the trial."""
    row = overview.trial_row(conn, trial_id, default_settings().requirements, published_only=True)
    if row is None or row.pending_at is not None:
        raise HTTPException(404, f"no trial {trial_id}")
    judgements = overview.trial_judgements(conn, trial_id, published_only=True)
    if not judgements and not search_db.public_recruiting(conn, trial_id):
        raise HTTPException(404, f"no trial {trial_id}")
    chosen = shown_judgement(judgements, run)
    if chosen is None:
        return row, None
    return row, chosen.run_id


def form_page(
    request: Request, row: overview.TrialRow, run_id: int | None, typed: form.Typed, errors: list[str]
) -> HTMLResponse:
    context = {
        "row": row,
        "run_id": run_id,
        "typed": typed,
        "question": question.ask(),
        "errors": errors,
        "limits": form,
    }
    status_code = 200
    if errors:
        status_code = 400
    # never cached: after an error the page holds what was typed
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}
    return TEMPLATES.TemplateResponse(request, "report_form.html", context, status_code=status_code, headers=headers)


@router.get("/trials/{trial_id}/report", response_class=HTMLResponse)
def report_form(request: Request, trial_id: int, run: int | None = None) -> HTMLResponse:
    needs_contact()
    with db.connect_system() as conn:
        row, run_id = reported_page(conn, trial_id, run)
    return form_page(request, row, run_id, form.Typed(), [])


@router.get("/trials/{trial_id}/report/sent", response_class=HTMLResponse)
def report_sent(request: Request, trial_id: int) -> HTMLResponse:
    return TEMPLATES.TemplateResponse(request, "report_sent.html", {"trial_id": trial_id})


@router.post("/trials/{trial_id}/report")
def send_report(
    request: Request,
    trial_id: int,
    email: Annotated[str, Form()] = "",
    message: Annotated[str, Form()] = "",
    run: Annotated[str, Form()] = "",
    website: Annotated[str, Form()] = "",
    token: Annotated[str, Form()] = "",
    answer: Annotated[str, Form()] = "",
) -> Response:
    """Keep a visitor's report. It changes nothing on the trial's page: an admin looks at it first. What was typed
    is never put in an address or a log line."""
    needs_contact()
    typed = form.cleaned(form.Typed(email, message))
    shown_run = None
    if run.isascii() and run.isdigit() and len(run) < 10:
        shown_run = int(run)
    with db.connect_system() as conn:
        row, run_id = reported_page(conn, trial_id, shown_run)
        if website:
            # a field people don't see: a program filled it in, and needn't know that nothing was kept
            return see_other(f"/trials/{trial_id}/report/sent")
        errors = form.problems(typed)
        if not errors:
            wrong = question.problem(token, answer)
            if wrong is not None:
                errors.append(wrong)
        if errors:
            return form_page(request, row, run_id, typed, errors)
        site_full = feedback_db.sent_in_the_last_hour(conn) >= SITE_LIMIT
        if site_full or not report_throttle.try_counted([network_address(request)]):
            log.warning("a report on trial %s was refused: too many in the last hour", trial_id)
            return form_page(request, row, run_id, typed, ["Too many reports just now. Please try in an hour."])
        report = feedback_db.NewReport(
            trial_id=trial_id,
            run_id=run_id,
            email=or_none(typed.email),
            message=typed.message,
        )
        report_id = feedback_db.save(conn, report)
    log.info("report %s on trial %s was sent", report_id, trial_id)
    return see_other(f"/trials/{trial_id}/report/sent")


@router.get("/privacy", response_class=HTMLResponse)
def privacy_page(request: Request) -> HTMLResponse:
    """What happens to a visitor's personal data, and who to write to."""
    return TEMPLATES.TemplateResponse(request, "privacy.html", {"contact": needs_contact()})


# --- admins ----------------------------------------------------------------------------------------


@router.get("/admin/reports", response_class=HTMLResponse)
def reports_page(
    request: Request, tab: str = "open", page: int = 1, user: auth_db.User = Depends(Requires("report.handle"))
) -> HTMLResponse:
    still_open = tab != "closed"
    page = min(max(page, 1), LAST_PAGE)
    with db.connect_system() as conn:
        open_reports = feedback_db.count(conn, True)
        closed_reports = feedback_db.count(conn, False)
        rows = feedback_db.reports(conn, still_open, offset=(page - 1) * REPORTS_PER_PAGE, limit=REPORTS_PER_PAGE)
        pending = feedback_db.pending_trials(conn)
    total = open_reports if still_open else closed_reports
    context = {
        "rows": rows,
        "still_open": still_open,
        "open_reports": open_reports,
        "closed_reports": closed_reports,
        "pending": pending,
        "outcomes": feedback_db.OUTCOMES,
        "contact": config.privacy_contact(),
        "page": page,
        "pages": max(1, -(-total // REPORTS_PER_PAGE)),
    }
    headers = {"Cache-Control": "no-store"}
    return TEMPLATES.TemplateResponse(request, "admin_reports.html", context, headers=headers)


@router.post("/admin/reports/{report_id}/close")
def close_report(
    report_id: int,
    outcome: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
    user: auth_db.User = Depends(Requires("report.handle")),
) -> Response:
    if outcome not in feedback_db.OUTCOMES:
        raise HTTPException(400, "not a way to close a report")
    with db.connect(actor=user.email) as conn:
        feedback_db.close(conn, report_id, outcome, or_none(note.replace("\x00", "")))
    return see_other("/admin/reports")


@router.post("/admin/reports/{report_id}/erase")
def erase_report(report_id: int, user: auth_db.User = Depends(Requires("report.handle"))) -> Response:
    """Forget whoever sent this report: their details go from all their reports. It can't be undone."""
    with db.connect(actor=user.email) as conn:
        feedback_db.erase_person(conn, report_id)
    return see_other("/admin/reports")

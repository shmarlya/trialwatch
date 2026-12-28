"""Visitors' reports that something on a trial's page is wrong (feedback.trial_report, ADR-014). They hold
personal data: only admins' pages read them, the audit log keeps none of it (its trigger leaves those columns
out), and erase_old deletes it 12 months after a report was closed."""

from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.rows import class_row

from trialwatch.db.overview import _NAME

FIXED = "fixed"
NOT_AN_ERROR = "not an error"
# How an admin closes a report; 'details deleted' closes an open one whose details were deleted
OUTCOMES = (FIXED, NOT_AN_ERROR)


@dataclass(frozen=True)
class NewReport:
    """What the form sends, checked (feedback/form.py)."""

    trial_id: int
    # the run whose result the page showed; None: it showed none
    run_id: int | None
    email: str | None
    message: str


@dataclass(frozen=True)
class TrialReport:
    """A report as admins see it; its email is None when not given, and its
    email and message once deleted."""

    id: int
    created_at: datetime
    trial_id: int
    trial: str
    # the trial is hidden from the public now (ADR-013)
    trial_pending: bool
    run_id: int | None
    email: str | None
    message: str | None
    status: str
    closed_at: datetime | None
    closed_by: str | None
    note: str | None
    erased_at: datetime | None


@dataclass(frozen=True)
class PendingTrial:
    id: int
    name: str
    pending_at: datetime
    pending_by: str
    pending_note: str | None


def save(conn: psycopg.Connection, report: NewReport) -> int:
    row = conn.execute(
        "INSERT INTO feedback.trial_report (trial_id, run_id, email, message) VALUES (%s, %s, %s, %s) RETURNING id",
        (report.trial_id, report.run_id, report.email, report.message),
    ).fetchone()
    return row[0]


def sent_in_the_last_hour(conn: psycopg.Connection) -> int:
    row = conn.execute(
        "SELECT count(*)::int FROM feedback.trial_report WHERE created_at > clock_timestamp() - interval '1 hour'"
    ).fetchone()
    return row[0]


def open_count(conn: psycopg.Connection) -> int:
    return conn.execute("SELECT count(*)::int FROM feedback.trial_report WHERE status = 'open'").fetchone()[0]


def count(conn: psycopg.Connection, still_open: bool) -> int:
    row = conn.execute(
        "SELECT count(*)::int FROM feedback.trial_report WHERE (status = 'open') = %s", (still_open,)
    ).fetchone()
    return row[0]


def reports(conn: psycopg.Connection, still_open: bool, offset: int, limit: int) -> list[TrialReport]:
    """The open reports, or the closed ones, the newest first."""
    with conn.cursor(row_factory=class_row(TrialReport)) as cur:
        return cur.execute(
            f"""
            SELECT f.id, f.created_at, f.trial_id, {_NAME} AS trial, t.pending_at IS NOT NULL AS trial_pending,
                   f.run_id, f.email, f.message, f.status, f.closed_at,
                   a.name AS closed_by, f.note, f.erased_at
            FROM feedback.trial_report f
            JOIN core.trial t ON t.id = f.trial_id
            LEFT JOIN core.actor a ON a.id = f.closed_by
            WHERE (f.status = 'open') = %(open)s
            ORDER BY f.created_at DESC, f.id DESC
            OFFSET %(offset)s LIMIT %(limit)s
            """,
            {"open": still_open, "offset": offset, "limit": limit},
        ).fetchall()


def pending_trials(conn: psycopg.Connection) -> list[PendingTrial]:
    """The trials hidden from the public now, the longest hidden first."""
    with conn.cursor(row_factory=class_row(PendingTrial)) as cur:
        return cur.execute(
            f"""
            SELECT t.id, {_NAME} AS name, t.pending_at, a.name AS pending_by, t.pending_note
            FROM core.trial t JOIN core.actor a ON a.id = t.pending_by
            WHERE t.pending_at IS NOT NULL
            ORDER BY t.pending_at, t.id
            """
        ).fetchall()


def close(conn: psycopg.Connection, report_id: int, outcome: str, note: str | None) -> bool:
    """Close an open report, as the session's actor. False if it is not open."""
    if outcome not in OUTCOMES:
        raise ValueError(f"a report is closed as one of {', '.join(OUTCOMES)}")
    cursor = conn.execute(
        "UPDATE feedback.trial_report SET status = %s, note = %s, closed_at = clock_timestamp(), "
        "closed_by = current_setting('trialwatch.actor')::bigint WHERE id = %s AND status = 'open'",
        (outcome, note, report_id),
    )
    return cursor.rowcount == 1


# What erasing deletes: everything someone wrote, the admins' note too (it may name the person)
_ERASED = "email = NULL, message = NULL, note = NULL, erased_at = clock_timestamp()"


def erase_person(conn: psycopg.Connection, report_id: int) -> int:
    """Delete the details of whoever sent this report, from every report sent with the same email address (only
    this one, when it has none); an open one is closed with that. Returns how many reports it was."""
    with conn.transaction():
        # whoever sent it may have sent others: found by the email before it is gone
        reports_of = conn.execute(
            "SELECT f.id FROM feedback.trial_report f JOIN feedback.trial_report this ON this.id = %s "
            "WHERE f.erased_at IS NULL AND (f.id = this.id OR lower(f.email) = lower(this.email))",
            (report_id,),
        ).fetchall()
        ids = [row[0] for row in reports_of]
        conn.execute(
            "UPDATE feedback.trial_report SET status = 'details deleted', closed_at = clock_timestamp(), "
            "closed_by = current_setting('trialwatch.actor')::bigint WHERE id = ANY(%s) AND status = 'open'",
            (ids,),
        )
        conn.execute(f"UPDATE feedback.trial_report SET {_ERASED} WHERE id = ANY(%s)", (ids,))
    return len(ids)


def erase_old(conn: psycopg.Connection) -> int:
    """Delete the personal details of every report closed 12 months ago or longer; returns how many."""
    cursor = conn.execute(
        f"UPDATE feedback.trial_report SET {_ERASED} "
        "WHERE erased_at IS NULL AND closed_at < clock_timestamp() - interval '12 months'"
    )
    return cursor.rowcount

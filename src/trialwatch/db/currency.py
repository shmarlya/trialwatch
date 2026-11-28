"""Queries behind the currency report (jobs/currency.py): which trials are not current since a moment, and
why, step by step."""

from collections.abc import Sequence
from datetime import datetime

import psycopg


def not_transferred(conn: psycopg.Connection, since: datetime) -> list[tuple[int, str, str]]:
    """(trial, source key, why) for every trial a source lists whose evidence was not transferred
    completely since `since`; a trial the source no longer lists is not refreshed (not_listed)."""
    rows = conn.execute(
        """
        SELECT e.trial_id, e.source_key,
               CASE WHEN e.status = 'complete' AND e.transferred_at >= %(since)s THEN NULL
                    WHEN e.status = 'not transferred' THEN 'never transferred'
                    WHEN e.status = 'failed' THEN 'transfer failed: ' || coalesce(left(e.errors::text, 200), '')
                    WHEN e.status = 'stale' THEN 'changed at the source since its transfer'
                    ELSE 'not transferred since the refresh began' END AS why
          FROM core.evidence_status e
         WHERE e.listed AND e.delisted_at IS NULL
        """,
        {"since": since},
    ).fetchall()
    found = []
    for trial_id, key, why in rows:
        if why is not None:
            found.append((trial_id, key, why))
    return found


def listed(conn: psycopg.Connection) -> int:
    """How many trials their sources list now."""
    row = conn.execute("SELECT count(*) FROM core.evidence_status WHERE listed AND delisted_at IS NULL").fetchone()
    return row[0]


def not_listed(conn: psycopg.Connection) -> int:
    """How many trials their source no longer lists (kept as they were, not refreshed)."""
    row = conn.execute("SELECT count(*) FROM core.evidence_status WHERE delisted_at IS NOT NULL").fetchone()
    return row[0]


def ocr_missing(
    conn: psycopg.Connection, kinds: Sequence[str], max_pages: int, looks_for: str
) -> list[tuple[int, str]]:
    """(trial, why) for every trial with a file of these kinds, of at most max_pages pages, that OCR has not
    looked at for `looks_for` (trials/ocr.LOOKS_FOR), or whose OCR failed."""
    rows = conn.execute(
        """
        SELECT DISTINCT l.trial_id,
               CASE WHEN f.ocr_error IS NOT NULL THEN 'OCR failed: ' || left(f.ocr_error, 200)
                    ELSE 'OCR has not looked at its pages' END
          FROM core.trial_document l
          JOIN core.document_current d ON d.id = l.document_id AND d.kind = ANY(%(kinds)s)
          JOIN core.file f ON f.sha256 = d.file_sha256 AND f.pages_extracted_at IS NOT NULL
         WHERE l.removed_at IS NULL
           AND (f.ocr_error IS NOT NULL OR f.ocr_looked_for IS DISTINCT FROM %(looks_for)s)
           AND (SELECT count(*) FROM core.page p WHERE p.file_sha256 = f.sha256) <= %(max)s
        """,
        {"kinds": list(kinds), "max": max_pages, "looks_for": looks_for},
    ).fetchall()
    return [(trial_id, why) for trial_id, why in rows]


def check_state(
    conn: psycopg.Connection, trial_ids: Sequence[int], requirements: str, since: datetime
) -> dict[int, str]:
    """Why each of these trials has no judgement current since `since` against the requirement set (made or
    confirmed by a run that started since, and not outdated); the trials not named have one. A check that
    failed with the same kind of error as the trial's last check before `since` says so: it fails alike each
    time."""
    rows = conn.execute(
        """
        SELECT t.id,
               c.checked_at >= %(since)s AND NOT c.outdated AS current,
               (SELECT j.error FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
                 WHERE j.trial_id = t.id AND r.requirements = %(requirements)s AND r.started_at >= %(since)s
                 ORDER BY j.run_id DESC LIMIT 1) AS error,
               c.trial_id IS NOT NULL AS judged, c.outdated,
               (SELECT j.error FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
                 WHERE j.trial_id = t.id AND r.requirements = %(requirements)s AND r.started_at < %(since)s
                 ORDER BY j.run_id DESC LIMIT 1) AS error_before
          FROM unnest(%(ids)s::bigint[]) AS t(id)
          LEFT JOIN checks.judgement_current c ON c.trial_id = t.id AND c.requirements = %(requirements)s
        """,
        {"ids": list(trial_ids), "requirements": requirements, "since": since},
    ).fetchall()
    found = {}
    for trial_id, current, error, judged, outdated, error_before in rows:
        if current:
            continue
        if error is not None and error_before is not None and _error_kind(error) == _error_kind(error_before):
            # asked (and paid for) again each refresh, failing alike: worth a person's look
            found[trial_id] = f"check failed again, as before the refresh: {error[:200]}"
        elif error is not None:
            found[trial_id] = f"check failed: {error[:200]}"
        elif outdated:
            found[trial_id] = "its judgement is outdated: evidence changed after it was checked"
        elif judged:
            found[trial_id] = "not checked since the refresh began"
        else:
            found[trial_id] = "never judged"
    return found


def _error_kind(error: str) -> str:
    """An error without its details (the part before its first colon): one that fails alike each time, its
    request id or counts aside."""
    return error.split(":", 1)[0].strip()


def untagged(conn: psycopg.Connection) -> list[int]:
    """Recruiting trials with no tags for their current profile."""
    rows = conn.execute(
        """
        SELECT d.trial_id FROM search.document d
         WHERE d.recruiting
           AND NOT EXISTS (SELECT FROM core.trial_source ts JOIN core.source_listing l USING (source_id, source_key)
                           WHERE ts.trial_id = d.trial_id AND (l.recruiting IS FALSE OR l.delisted_at IS NOT NULL))
           AND NOT EXISTS (SELECT FROM search.annotation a
                           WHERE a.trial_id = d.trial_id AND a.profile_hash = d.profile_hash AND a.error IS NULL)
         ORDER BY d.trial_id
        """
    ).fetchall()
    return [row[0] for row in rows]


def lock_refresh(conn: psycopg.Connection, since: str) -> None:
    """Within the transaction, the refresh that began at `since` is this session's alone (an advisory lock):
    two of its jobs ending at once decide one after the other which writes the currency report."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('trialwatch.currency'), hashtext(%s))", (since,))


def mark_ending(conn: psycopg.Connection, job_id: int) -> None:
    """The job has done its work and is ending: for the currency report it counts as ended."""
    conn.execute(
        "UPDATE jobs.job SET result = coalesce(result, '{}'::jsonb) || '{\"ending\": true}'::jsonb WHERE id = %s",
        (job_id,),
    )


def open_refresh_jobs(conn: psycopg.Connection, since: str, but: int | None) -> int:
    """How many jobs of the refresh that began at `since` are still open: its automatic tagging and check jobs,
    and the refresh itself (the one they name); not counting job `but` and those ending (mark_ending)."""
    row = conn.execute(
        """
        SELECT count(*) FROM jobs.job j
         WHERE j.finished_at IS NULL AND j.id IS DISTINCT FROM %(but)s
           AND (j.result->>'ending') IS DISTINCT FROM 'true'
           AND ((j.automatic AND j.kind IN ('check', 'annotate') AND j.params->>'since' = %(since)s)
                OR (j.kind = 'refresh' AND j.id IN (SELECT (q.params->>'refresh')::bigint FROM jobs.job q
                                                     WHERE q.params->>'since' = %(since)s AND q.params ? 'refresh')))
        """,
        {"since": since, "but": but},
    ).fetchone()
    return row[0]

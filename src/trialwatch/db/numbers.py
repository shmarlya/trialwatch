"""How many trials TrialWatch follows, and how many of them each page counts: every trial (the trials page),
recruiting now (patient search), with a results document, with a summary of results, and checked (the checked
trials page). Per source and in all, so a person can see why the pages' numbers differ: most trials are still
running, and only a trial whose registry holds a results document can be checked. Pending trials (ADR-013) are in
no number."""

from dataclasses import dataclass

import psycopg
from psycopg.rows import class_row

from trialwatch.db.search import STILL_RECRUITING


@dataclass(frozen=True)
class TrialNumbers:
    # the source's code and name; None for every source together
    source: str | None
    name: str | None
    trials: int
    # as patient search finds them (db/search.py)
    recruiting: int
    # a document of a kind that holds results (core.document_kind.has_results)
    with_results: int
    # a summary of results, the kind the check reads first
    with_summary: int
    # a judgement under the requirement set, as the checked trials page lists them
    checked: int


def trial_numbers(conn: psycopg.Connection, requirements: str) -> list[TrialNumbers]:
    """Each source's numbers (the sources that hold a trial, in registry order), then every source's
    together: a trial two sources hold counts once there."""
    with conn.cursor(row_factory=class_row(TrialNumbers)) as cur:
        return cur.execute(
            f"""
            WITH recruiting AS (
                SELECT d.trial_id FROM search.document d WHERE d.recruiting AND {STILL_RECRUITING}
            ),
            with_results AS (
                SELECT l.trial_id, bool_or(d.kind = 'results-summary') AS summary FROM core.trial_document l
                JOIN core.document d ON d.id = l.document_id
                JOIN core.document_kind k ON k.code = d.kind AND k.has_results
                WHERE l.removed_at IS NULL
                GROUP BY l.trial_id
            ),
            checked AS (
                SELECT DISTINCT trial_id FROM checks.judgement_current WHERE requirements = %(requirements)s
            ),
            t AS (
                SELECT t.id, ts.source_id, r.trial_id IS NOT NULL AS recruiting,
                       w.trial_id IS NOT NULL AS with_results, w.summary AS with_summary, c.trial_id IS NOT NULL AS checked
                FROM core.trial t
                LEFT JOIN core.trial_source ts ON ts.trial_id = t.id
                LEFT JOIN recruiting r ON r.trial_id = t.id
                LEFT JOIN with_results w ON w.trial_id = t.id
                LEFT JOIN checked c ON c.trial_id = t.id
                WHERE t.merged_into IS NULL AND t.pending_at IS NULL
            )
            SELECT s.code AS source, s.name,
                   count(DISTINCT t.id)::int AS trials,
                   count(DISTINCT t.id) FILTER (WHERE t.recruiting)::int AS recruiting,
                   count(DISTINCT t.id) FILTER (WHERE t.with_results)::int AS with_results,
                   count(DISTINCT t.id) FILTER (WHERE t.with_summary)::int AS with_summary,
                   count(DISTINCT t.id) FILTER (WHERE t.checked)::int AS checked
            FROM t LEFT JOIN core.source s ON s.id = t.source_id
            GROUP BY GROUPING SETS ((s.id, s.code, s.name), ())
            ORDER BY GROUPING(s.id), s.id
            """,
            {"requirements": requirements},
        ).fetchall()

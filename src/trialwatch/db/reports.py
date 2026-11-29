"""Queries behind the public reports (web/reports.py): checked trials by result, per country and per primary
sponsor, and sponsors within a country. Every count is of each trial's current published judgement, withdrawn
ones left out, as on the checked trials page's charts (overview.reported_by_country)."""

import time
from dataclasses import dataclass

import psycopg
from psycopg import pq
from psycopg.rows import class_row

from trialwatch.db.core import LOCK_REPORTS, lock_key
from trialwatch.db.overview import _RESULT_COUNTS, like_text


@dataclass(frozen=True)
class SponsorReportRow:
    """A primary sponsor's checked trials by result (in one country, or everywhere)."""

    id: int
    name: str
    country: str | None
    full: int
    not_full: int
    undecided: int
    total: int
    # the countries its checked trials run in
    countries: int

    @property
    def reported(self) -> float:
        """The share of its checked trials that posted full results, 0 to 100."""
        return 100 * self.full / self.total


@dataclass(frozen=True)
class CountryReportRow:
    """A country's checked trials by result (of one sponsor, or all)."""

    name: str
    full: int
    not_full: int
    undecided: int
    total: int

    @property
    def reported(self) -> float:
        return 100 * self.full / self.total


# The trials a report counts are kept, not worked out per page view (migration 20261129120000): each checked
# trial's current published result (checks.reported_trial), once per country it runs in
# (checks.reported_trial_country, `key` its lower-cased name) and once per primary sponsor
# (checks.reported_trial_sponsor). refresh() works them out again after what they count changed.
REPORTED = ("checks.reported_trial", "checks.reported_trial_country", "checks.reported_trial_sponsor")
# The sponsors one report page lists
SPONSORS_SHOWN = 100

_IN_COUNTRY = """(%(country)s::text IS NULL OR EXISTS (
        SELECT FROM checks.reported_trial_country c
         WHERE c.trial_id = jc.trial_id AND c.requirements = jc.requirements AND c.key = lower(%(country)s)))"""
_OF_SPONSOR = """(%(organisation)s::bigint IS NULL OR EXISTS (
        SELECT FROM checks.reported_trial_sponsor s
         WHERE s.trial_id = jc.trial_id AND s.requirements = jc.requirements AND s.organisation_id = %(organisation)s))"""
_SPONSORS = (
    """
    FROM checks.reported_trial_sponsor jc JOIN core.organisation o ON o.id = jc.organisation_id
    WHERE jc.requirements = %(requirements)s AND """
    + _IN_COUNTRY
    + """
      AND (%(search)s::text IS NULL OR o.name ILIKE '%%' || %(search)s || '%%')
"""
)


def stale(conn: psycopg.Connection) -> bool:
    """Whether something the reports count changed since they were last worked out."""
    return conn.execute("SELECT EXISTS (SELECT FROM checks.report_change)").fetchone()[0]


def refresh(conn: psycopg.Connection, wait: bool = False) -> bool:
    """Work out again what the reports count, while pages go on reading the counts from before. Another
    session doing it already: with `wait`, do it again once that one is done (what it may have missed is
    counted); else False (what changed meanwhile stays noted, for the next time)."""
    key = lock_key(LOCK_REPORTS, 0)
    # the lock is taken before the transaction starts, so its snapshot sees what the session before committed
    if wait:
        conn.execute("SELECT pg_advisory_lock(%s)", (key,))
    elif not conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0]:
        return False
    try:
        # its own transaction (not one the caller has open, as a test's): one snapshot for all three views,
        # so they agree with each other and with the changes deleted below
        own = conn.info.transaction_status == pq.TransactionStatus.IDLE
        with conn.transaction():
            if own:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            # a page's connection gives up after a while (db.WEB_STATEMENT_TIMEOUT); this may take longer
            conn.execute("SET LOCAL statement_timeout = 0")
            started = time.monotonic()
            # what was noted before the snapshot is in what is worked out below; what is noted later stays
            conn.execute("DELETE FROM checks.report_change")
            for view in REPORTED:
                conn.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view}")
            took_ms = round(1000 * (time.monotonic() - started))
            conn.execute("UPDATE checks.report_refresh SET at = clock_timestamp(), took_ms = %s", (took_ms,))
    finally:
        if conn.info.transaction_status != pq.TransactionStatus.INERROR and not conn.closed:
            conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
    return True


def sponsors(
    conn: psycopg.Connection,
    requirements: str,
    country: str | None = None,
    search: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> list[SponsorReportRow]:
    """The primary sponsors with a checked trial (running in `country`, when given; whose name contains
    `search`, when given), most checked trials first; each with the countries all its checked trials run in."""
    with conn.cursor(row_factory=class_row(SponsorReportRow)) as cur:
        return cur.execute(
            """
            SELECT p.*, (SELECT count(DISTINCT c.key)::int
                           FROM checks.reported_trial_sponsor s
                           JOIN checks.reported_trial_country c ON c.trial_id = s.trial_id
                                                                AND c.requirements = s.requirements
                          WHERE s.requirements = %(requirements)s AND s.organisation_id = p.id) AS countries
            FROM (SELECT o.id, o.name, o.country, """
            + _RESULT_COUNTS
            + _SPONSORS
            + """
                  GROUP BY o.id, o.name, o.country
                  ORDER BY total DESC, o.name, o.id
                  OFFSET %(offset)s LIMIT %(limit)s) p
            ORDER BY p.total DESC, p.name, p.id
            """,
            {
                "requirements": requirements,
                "country": country,
                "search": like_text(search),
                "offset": offset,
                "limit": limit,
            },
        ).fetchall()


def sponsor_count(
    conn: psycopg.Connection, requirements: str, country: str | None = None, search: str | None = None
) -> int:
    """How many sponsors sponsors() finds, all pages together."""
    row = conn.execute(
        "SELECT count(DISTINCT o.id)::int" + _SPONSORS,
        {"requirements": requirements, "country": country, "search": like_text(search)},
    ).fetchone()
    return row[0]


def sponsor_countries(conn: psycopg.Connection, requirements: str, organisation_id: int) -> list[CountryReportRow]:
    """The countries a primary sponsor's checked trials run in, each with those trials by result (a trial counts
    once per country), most first."""
    with conn.cursor(row_factory=class_row(CountryReportRow)) as cur:
        return cur.execute(
            "SELECT min(jc.country) AS name, "
            + _RESULT_COUNTS
            + """
            FROM checks.reported_trial_sponsor s
            JOIN checks.reported_trial_country jc ON jc.trial_id = s.trial_id AND jc.requirements = s.requirements
            WHERE s.requirements = %(requirements)s AND s.organisation_id = %(organisation)s
            GROUP BY jc.key
            ORDER BY total DESC, name
            """,
            {"requirements": requirements, "organisation": organisation_id},
        ).fetchall()


def totals(
    conn: psycopg.Connection, requirements: str, country: str | None = None, organisation_id: int | None = None
) -> CountryReportRow:
    """Checked trials by result: all, in a country, of a primary sponsor, or both."""
    with conn.cursor(row_factory=class_row(CountryReportRow)) as cur:
        return cur.execute(
            "SELECT '' AS name, "
            + _RESULT_COUNTS
            + " FROM checks.reported_trial jc WHERE jc.requirements = %(requirements)s AND "
            + _IN_COUNTRY
            + " AND "
            + _OF_SPONSOR,
            {"requirements": requirements, "country": country, "organisation": organisation_id},
        ).fetchone()


@dataclass(frozen=True)
class Sponsor:
    id: int
    name: str
    kind: str | None
    country: str | None


def sponsor(conn: psycopg.Connection, organisation_id: int) -> Sponsor | None:
    """An organisation (the one it was merged into, if it was)."""
    with conn.cursor(row_factory=class_row(Sponsor)) as cur:
        return cur.execute(
            "SELECT o.id, o.name, o.kind, o.country FROM core.organisation o "
            "WHERE o.id = (SELECT coalesce(merged_into, id) FROM core.organisation WHERE id = %s)",
            (organisation_id,),
        ).fetchone()

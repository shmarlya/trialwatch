"""Queries behind the public reports (web/reports.py): checked trials by result, per country and per primary
sponsor, and sponsors within a country. Every count is of each trial's current published judgement, withdrawn
ones left out, as on the checked trials page's charts (overview.reported_by_country)."""

from dataclasses import dataclass

import psycopg
from psycopg.rows import class_row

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


# The checked trials a report counts: not merged, judged under the requirement set, not withdrawn
_CHECKED = """
    FROM core.trial t
    JOIN checks.judgement_current jc ON jc.trial_id = t.id AND jc.requirements = %(requirements)s
    WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL
"""
_PRIMARY_SPONSOR = """
    JOIN core.trial_sponsor s ON s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL
    JOIN core.organisation o ON o.id = s.organisation_id AND o.merged_into IS NULL
"""
_IN_COUNTRY = """(%(country)s::text IS NULL OR EXISTS (SELECT FROM core.trial_location l
                                                      WHERE l.trial_id = t.id AND lower(l.country) = lower(%(country)s)))"""


def sponsors(
    conn: psycopg.Connection, requirements: str, country: str | None = None, search: str | None = None
) -> list[SponsorReportRow]:
    """Every primary sponsor with a checked trial (running in `country`, when given; whose name contains
    `search`, when given), most checked trials first."""
    with conn.cursor(row_factory=class_row(SponsorReportRow)) as cur:
        return cur.execute(
            "SELECT o.id, o.name, o.country, "
            + _RESULT_COUNTS
            + """,
                   (SELECT count(DISTINCT lower(l.country))::int FROM core.trial_location l
                     JOIN checks.judgement_current j2 ON j2.trial_id = l.trial_id AND j2.requirements = %(requirements)s
                     JOIN core.trial_sponsor s2 ON s2.trial_id = l.trial_id AND s2.is_primary AND s2.removed_at IS NULL
                    WHERE s2.organisation_id = o.id AND j2.withdrawn_at IS NULL) AS countries
            FROM core.trial t
            JOIN checks.judgement_current jc ON jc.trial_id = t.id AND jc.requirements = %(requirements)s
            """
            + _PRIMARY_SPONSOR
            + """
            WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL AND """
            + _IN_COUNTRY
            + """
              AND (%(search)s::text IS NULL OR o.name ILIKE '%%' || %(search)s || '%%')
            GROUP BY o.id, o.name, o.country
            ORDER BY total DESC, o.name
            """,
            {"requirements": requirements, "country": country, "search": like_text(search)},
        ).fetchall()


def sponsor_countries(conn: psycopg.Connection, requirements: str, organisation_id: int) -> list[CountryReportRow]:
    """The countries a primary sponsor's checked trials run in, each with those trials by result (a trial counts
    once per country), most first."""
    with conn.cursor(row_factory=class_row(CountryReportRow)) as cur:
        return cur.execute(
            "SELECT min(places.country) AS name, "
            + _RESULT_COUNTS
            + """
            FROM core.trial t
            JOIN checks.judgement_current jc ON jc.trial_id = t.id AND jc.requirements = %(requirements)s
            JOIN core.trial_sponsor s ON s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL
                                     AND s.organisation_id = %(organisation)s
            JOIN LATERAL (SELECT lower(l.country) AS key, min(l.country) AS country FROM core.trial_location l
                          WHERE l.trial_id = t.id GROUP BY lower(l.country)) places ON true
            WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL
            GROUP BY places.key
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
            + _CHECKED
            + " AND "
            + _IN_COUNTRY
            + """
              AND (%(organisation)s::bigint IS NULL OR EXISTS (
                     SELECT FROM core.trial_sponsor s WHERE s.trial_id = t.id AND s.is_primary
                        AND s.removed_at IS NULL AND s.organisation_id = %(organisation)s))""",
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

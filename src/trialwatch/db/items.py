"""Queries behind the report on the 24 items of Annex IV (web/items.py): what each trial's current published
judgement says of every item, withdrawn ones left out. A judgement's parts are the items' answers
(checks/requirements.py ITEM_ANSWERS). A trial in which nobody took part is counted apart: most items make no
sense for it, so it is in no share."""

from dataclasses import dataclass

import psycopg
from psycopg.rows import class_row

from trialwatch.db.overview import _LATEST_REGISTERED, _LISTED_TITLE, _NAME

# The label of a trial in which nobody took part (checks/requirement_sets/annex-iv.json)
NOBODY = "nobody took part"
# The answers that make a trial incomplete
LACKING = ("missing", "partly reported")

_IN_COUNTRY = """(%(country)s::text IS NULL OR EXISTS (
        SELECT FROM core.trial_location l WHERE l.trial_id = t.id AND lower(l.country) = lower(%(country)s)))"""
_CURRENT = """
    FROM checks.judgement_latest cur
    JOIN checks.judgement j ON j.run_id = cur.run_id AND j.trial_id = cur.trial_id
    JOIN core.trial t ON t.id = cur.trial_id AND t.merged_into IS NULL"""
_COUNTED = """
   WHERE cur.requirements = %(requirements)s AND j.withdrawn_at IS NULL"""
_LABEL_COUNTS = """count(*) FILTER (WHERE j.label = 'complete')::int AS full,
       count(*) FILTER (WHERE j.label = 'incomplete')::int AS not_full,
       count(*) FILTER (WHERE j.label = 'undecided')::int AS undecided,
       count(*) FILTER (WHERE j.label <> %(nobody)s)::int AS total,
       count(*) FILTER (WHERE j.label = %(nobody)s)::int AS nobody"""


@dataclass(frozen=True)
class ItemTotals:
    """Checked trials by result, everywhere or in one country: complete (`full`), incomplete (`not_full`) and
    undecided make the `total`; those in which nobody took part are beside it."""

    name: str | None
    full: int
    not_full: int
    undecided: int
    total: int
    nobody: int


@dataclass(frozen=True)
class ItemCounts:
    """One item's answers over the checked trials in which somebody took part."""

    code: str
    reported: int
    partly: int
    missing: int
    not_applicable: int
    undecided: int

    @property
    def decided(self) -> int:
        """The trials the item applies to and has a decided answer for."""
        return self.reported + self.partly + self.missing

    @property
    def lacking(self) -> float | None:
        """The share of those trials that lack the item or a part of it, 0 to 100."""
        if self.decided == 0:
            return None
        return 100 * (self.partly + self.missing) / self.decided


@dataclass(frozen=True)
class ItemTrial:
    """A checked trial with what it lacks."""

    id: int
    name: str
    title: str | None
    sponsor: str | None
    label: str
    run_id: int
    parts: dict


def totals(conn: psycopg.Connection, requirements: str, country: str | None = None) -> ItemTotals:
    with conn.cursor(row_factory=class_row(ItemTotals)) as cur:
        return cur.execute(
            "SELECT %(country)s::text AS name, " + _LABEL_COUNTS + _CURRENT + _COUNTED + " AND " + _IN_COUNTRY,
            {"requirements": requirements, "country": country, "nobody": NOBODY},
        ).fetchone()


def by_country(conn: psycopg.Connection, requirements: str) -> list[ItemTotals]:
    """The same per country a trial runs in, most trials first; a trial counts once in each of its countries."""
    with conn.cursor(row_factory=class_row(ItemTotals)) as cur:
        return cur.execute(
            "SELECT min(c.country) AS name, "
            + _LABEL_COUNTS
            + _CURRENT
            + """
            JOIN LATERAL (SELECT lower(l.country) AS key, min(l.country) AS country
                            FROM core.trial_location l WHERE l.trial_id = t.id GROUP BY 1) c ON true"""
            + _COUNTED
            + " GROUP BY c.key ORDER BY total DESC, name",
            {"requirements": requirements, "nobody": NOBODY},
        ).fetchall()


def item_counts(conn: psycopg.Connection, requirements: str, country: str | None = None) -> list[ItemCounts]:
    """Each item's answers, in the items' order, over the trials in which somebody took part."""
    with conn.cursor(row_factory=class_row(ItemCounts)) as cur:
        return cur.execute(
            """SELECT part.code,
                      count(*) FILTER (WHERE part.answer = 'reported')::int AS reported,
                      count(*) FILTER (WHERE part.answer = 'partly reported')::int AS partly,
                      count(*) FILTER (WHERE part.answer = 'missing')::int AS missing,
                      count(*) FILTER (WHERE part.answer = 'not applicable')::int AS not_applicable,
                      count(*) FILTER (WHERE part.answer = 'undecided')::int AS undecided"""
            + _CURRENT
            + " CROSS JOIN LATERAL jsonb_each_text(j.parts) AS part(code, answer)"
            + _COUNTED
            + " AND j.label <> %(nobody)s AND "
            + _IN_COUNTRY
            + " GROUP BY part.code ORDER BY part.code",
            {"requirements": requirements, "country": country, "nobody": NOBODY},
        ).fetchall()


_TRIALS = (
    _CURRENT
    + f" LEFT JOIN LATERAL (SELECT {_LATEST_REGISTERED} AS r) reg ON true"
    + _COUNTED
    + " AND "
    + _IN_COUNTRY
    + """
     AND (%(label)s::text IS NULL OR j.label = %(label)s)
     AND (%(item)s::text IS NULL OR (j.parts->>%(item)s = ANY(%(lacking)s) AND j.label <> %(nobody)s))"""
)


def _trial_params(requirements: str, country: str | None, label: str | None, item: str | None) -> dict:
    return {
        "requirements": requirements,
        "country": country,
        "label": label,
        "item": item,
        "lacking": list(LACKING),
        "nobody": NOBODY,
    }


def trial_count(
    conn: psycopg.Connection,
    requirements: str,
    country: str | None = None,
    label: str | None = None,
    item: str | None = None,
) -> int:
    params = _trial_params(requirements, country, label, item)
    return conn.execute("SELECT count(*)::int" + _TRIALS, params).fetchone()[0]


def trials(
    conn: psycopg.Connection,
    requirements: str,
    country: str | None = None,
    label: str | None = None,
    item: str | None = None,
    offset: int = 0,
    limit: int | None = None,
) -> list[ItemTrial]:
    """The checked trials (in one country, with one label, or lacking one item), the newest judged first."""
    params = _trial_params(requirements, country, label, item)
    params.update({"offset": offset, "limit": limit})
    with conn.cursor(row_factory=class_row(ItemTrial)) as cur:
        return cur.execute(
            f"""SELECT t.id, {_NAME} AS name,
                       coalesce(reg.r->>'public_title', reg.r->>'full_title', {_LISTED_TITLE}) AS title,
                       (SELECT string_agg(o.name, ', ' ORDER BY o.name)
                          FROM core.trial_sponsor s JOIN core.organisation o ON o.id = s.organisation_id
                         WHERE s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL) AS sponsor,
                       j.label, j.run_id, j.parts"""
            + _TRIALS
            + " ORDER BY j.run_id DESC, t.id DESC OFFSET %(offset)s LIMIT %(limit)s",
            params,
        ).fetchall()


def asked_questions(conn: psycopg.Connection, run_id: int, trial_id: int) -> list[dict]:
    """The questions a run asked about a trial, as its trace has them (key, text, part, rule), in order."""
    row = conn.execute(
        "SELECT data->'questions' FROM checks.step WHERE run_id = %s AND trial_id = %s AND name = 'questions'"
        " ORDER BY seq LIMIT 1",
        (run_id, trial_id),
    ).fetchone()
    if row is None or row[0] is None:
        return []
    return row[0]

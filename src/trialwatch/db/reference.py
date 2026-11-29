"""Queries on core.reference_load: each load of reference data (GeoNames, MeSH), with the files it read."""

import psycopg
from psycopg.types.json import Jsonb


def start_load(conn: psycopg.Connection, name: str, license: str, params: dict) -> int:
    """A load of `name` (geonames, mesh) begins, by the session's actor; returns its id."""
    row = conn.execute(
        "INSERT INTO core.reference_load (name, license, params, created_by) "
        "VALUES (%s, %s, %s, current_setting('trialwatch.actor')::bigint) RETURNING id",
        (name, license, Jsonb(params)),
    ).fetchone()
    return row[0]


def finish_load(
    conn: psycopg.Connection, load_id: int, files: list[dict], counts: dict, version: str | None = None
) -> None:
    """The load ended: each file it read ({name, from, sha256}), the rows it holds, the release read."""
    conn.execute(
        "UPDATE core.reference_load SET files = %s, counts = %s, version = %s, finished_at = clock_timestamp() "
        "WHERE id = %s",
        (Jsonb(files), Jsonb(counts), version, load_id),
    )


# The reference data patient search reads and no source gives: GeoNames (places and countries, where
# each site is) and MeSH (what a condition's name means)
GEONAMES = "geonames"
MESH = "mesh"


def missing(conn: psycopg.Connection) -> list[str]:
    """The reference data not loaded at all (GEONAMES, MESH). Without GeoNames a search reads "Paris" and
    "France" as words in the trials' texts, not as where they recruit; without MeSH "heart attack" does
    not find myocardial infarction. The site still runs, so this is easy to miss (production, 2026-11)."""
    row = conn.execute("SELECT EXISTS (SELECT FROM geo.place), EXISTS (SELECT FROM vocab.mesh_descriptor)").fetchone()
    found = []
    if not row[0]:
        found.append(GEONAMES)
    if not row[1]:
        found.append(MESH)
    return found


# What follows a load, run after it commits, so a worker stopped or an attempt failed can leave it half
# done with the data itself there: every site found again with GeoNames, every search document built
# again with MeSH's concepts
GEOCODING = "geocoding"
REINDEX = "reindex"


def unfinished(conn: psycopg.Connection) -> list[str]:
    """What follows a load not done yet (GEOCODING, REINDEX): GeoNames is there and a site address was
    never looked for in it; MeSH is there and a search document was built before its latest load ended.
    A retry, or the next worker start, finds it here and carries on."""
    row = conn.execute(
        """
        SELECT EXISTS (SELECT FROM geo.place)
               AND EXISTS (SELECT FROM core.trial_location l
                           WHERE (l.city_key <> '' OR l.postcode_key <> '')
                             AND NOT EXISTS (SELECT FROM geo.address_point a
                                             WHERE a.country_key = l.country_key AND a.postcode_key = l.postcode_key
                                               AND a.city_key = l.city_key)),
               EXISTS (SELECT FROM vocab.mesh_descriptor)
               AND EXISTS (SELECT FROM search.document d
                           WHERE d.built_at < (SELECT max(finished_at) FROM core.reference_load
                                               WHERE name = 'mesh'))
        """
    ).fetchone()
    found = []
    if row[0]:
        found.append(GEOCODING)
    if row[1]:
        found.append(REINDEX)
    return found


def to_do(conn: psycopg.Connection) -> list[str]:
    """What a reference job has to do: the data missing, then what follows a load left half done."""
    return missing(conn) + unfinished(conn)

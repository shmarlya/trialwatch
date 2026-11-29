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

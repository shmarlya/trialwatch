"""Queries on the companies schema: the companies that may get an access key, and their keys (ADR-016). A key is
kept only as its SHA-256, which the audit log leaves out. Everything here writes as the session's actor."""

from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.rows import class_row

# Who is writing, for the created_by and ended_by columns
_ACTOR = "current_setting('trialwatch.actor')::bigint"


@dataclass(frozen=True)
class Company:
    """A company with its newest key: `key_id` is None when it never had one, `key_ended_at` when that key works."""

    id: int
    name: str
    created_at: datetime
    created_by: str
    key_id: int | None
    key_created_at: datetime | None
    key_ended_at: datetime | None
    key_ended_by: str | None

    @property
    def has_working_key(self) -> bool:
        return self.key_id is not None and self.key_ended_at is None


@dataclass(frozen=True)
class WorkingKey:
    company: str
    key_sha256: bytes


def companies(conn: psycopg.Connection) -> list[Company]:
    """Every company by name, with its newest key."""
    with conn.cursor(row_factory=class_row(Company)) as cur:
        return cur.execute(
            """
            SELECT c.id, c.name, c.created_at, creator.name AS created_by,
                   k.id AS key_id, k.created_at AS key_created_at, k.ended_at AS key_ended_at,
                   ender.name AS key_ended_by
            FROM companies.company c
            JOIN core.actor creator ON creator.id = c.created_by
            LEFT JOIN LATERAL (
                SELECT id, created_at, ended_at, ended_by FROM companies.access_key
                WHERE company_id = c.id ORDER BY id DESC LIMIT 1
            ) k ON true
            LEFT JOIN core.actor ender ON ender.id = k.ended_by
            ORDER BY lower(c.name)
            """
        ).fetchall()


def add_company(conn: psycopg.Connection, name: str) -> int | None:
    """A new company, without a key; None when one has that name already (in any capitals)."""
    row = conn.execute(
        f"INSERT INTO companies.company (name, created_by) VALUES (%s, {_ACTOR}) "
        "ON CONFLICT ((lower(name))) DO NOTHING RETURNING id",
        (name,),
    ).fetchone()
    if row is None:
        return None
    return row[0]


def company_name(conn: psycopg.Connection, company_id: int) -> str | None:
    row = conn.execute("SELECT name FROM companies.company WHERE id = %s", (company_id,)).fetchone()
    if row is None:
        return None
    return row[0]


def give_key(conn: psycopg.Connection, company_id: int, key_sha256: bytes, replaces: int | None = None) -> bool:
    """A new key for the company, in place of the working key `replaces` (None: it has none that works). False, and
    nothing changed, when that is not so any more."""
    with conn.transaction():
        if replaces is not None and not end_key(conn, company_id, replaces):
            return False
        cursor = conn.execute(
            f"INSERT INTO companies.access_key (company_id, key_sha256, created_by) VALUES (%s, %s, {_ACTOR}) "
            "ON CONFLICT (company_id) WHERE ended_at IS NULL DO NOTHING",
            (company_id, key_sha256),
        )
    return cursor.rowcount == 1


def end_key(conn: psycopg.Connection, company_id: int, key_id: int) -> bool:
    """End this key of the company; False when it doesn't work any more (or is not the company's)."""
    cursor = conn.execute(
        f"UPDATE companies.access_key SET ended_at = clock_timestamp(), ended_by = {_ACTOR} "
        "WHERE id = %s AND company_id = %s AND ended_at IS NULL",
        (key_id, company_id),
    )
    return cursor.rowcount == 1


def working_keys(conn: psycopg.Connection) -> list[WorkingKey]:
    with conn.cursor(row_factory=class_row(WorkingKey)) as cur:
        return cur.execute(
            """
            SELECT c.name AS company, k.key_sha256
            FROM companies.access_key k JOIN companies.company c ON c.id = k.company_id
            WHERE k.ended_at IS NULL
            ORDER BY k.id
            """
        ).fetchall()

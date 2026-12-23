"""Queries on what TrialWatch records about itself (core.metric_point, core.log_event; migration
*_health.sql): writing each minute's metrics and warnings, reading them back for /admin/health and the
worker's alerts (trialwatch.health), and forgetting old ones."""

from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg
from psycopg.rows import class_row
from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class Point:
    """One minute's value of one metric for one set of attributes (see core.metric_point)."""

    at: datetime
    service: str
    name: str
    attributes: dict
    value: float
    count: int | None = None
    bounds: list[float] | None = None
    buckets: list[int] | None = None


@dataclass(frozen=True)
class LogEvent:
    at: datetime
    service: str
    level: str
    logger: str
    message: str
    exception: str | None
    trace_id: str | None


def write_points(conn: psycopg.Connection, points: list[Point]) -> None:
    rows = []
    for point in points:
        bounds = None
        if point.bounds is not None:
            # a bound may come as an int (1, 5): Postgres's array takes one type
            bounds = [float(bound) for bound in point.bounds]
        row = (
            point.at,
            point.service,
            point.name,
            Jsonb(point.attributes),
            point.value,
            point.count,
            bounds,
            point.buckets,
        )
        rows.append(row)
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO core.metric_point (at, service, name, attributes, value, count, bounds, buckets) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            rows,
        )


def write_log_events(conn: psycopg.Connection, events: list[LogEvent]) -> None:
    rows = []
    for event in events:
        rows.append(
            (event.at, event.service, event.level, event.logger, event.message, event.exception, event.trace_id)
        )
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO core.log_event (at, service, level, logger, message, exception, trace_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            rows,
        )


def forget(conn: psycopg.Connection, points_older_than: timedelta, logs_older_than: timedelta) -> tuple[int, int]:
    """Drop metric points and log lines older than these; returns how many of each."""
    points = conn.execute("DELETE FROM core.metric_point WHERE at < now() - %s", (points_older_than,)).rowcount
    logs = conn.execute("DELETE FROM core.log_event WHERE at < now() - %s", (logs_older_than,)).rowcount
    return points, logs


# --- reading ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Total:
    """A metric summed over a time, for one value of an attribute ('' when it has none)."""

    key: str
    value: float
    count: int


def totals(conn: psycopg.Connection, name: str, since: datetime, attribute: str) -> list[Total]:
    """A counter's or histogram's sum (value) and, for a histogram, how many it measured (count) since
    `since`, by one of its attributes, largest first."""
    with conn.cursor(row_factory=class_row(Total)) as cursor:
        cursor.execute(
            "SELECT coalesce(attributes->>%(attribute)s, '') AS key, sum(value) AS value, "
            "       coalesce(sum(count), 0)::bigint AS count "
            "FROM core.metric_point WHERE name = %(name)s AND at > %(since)s "
            "GROUP BY 1 ORDER BY 2 DESC, 1",
            {"name": name, "since": since, "attribute": attribute},
        )
        return cursor.fetchall()


@dataclass(frozen=True)
class Distribution:
    """A histogram over a time, for one value of an attribute: how many, how many in each bucket (as in
    core.metric_point), and how many of them had `failed` (a server error, for requests)."""

    key: str
    count: int
    total: float
    failed: int
    bounds: list[float]
    buckets: list[int]


def distributions(
    conn: psycopg.Connection,
    name: str,
    since: datetime,
    attribute: str,
    failed_attribute: str = "",
    failed_value: str = "",
) -> list[Distribution]:
    """A histogram's points since `since`, added up by one of its attributes, busiest first. Its bucket
    bounds are the same in every point (telemetry.py sets them), so the buckets add up place by place."""
    with conn.cursor(row_factory=class_row(Distribution)) as cursor:
        cursor.execute(
            """
            WITH points AS (
                SELECT coalesce(attributes->>%(attribute)s, '') AS key, count, value, bounds, buckets,
                       attributes->>%(failed_attribute)s = %(failed_value)s AS failed
                  FROM core.metric_point
                 WHERE name = %(name)s AND at > %(since)s AND buckets IS NOT NULL
            ), places AS (
                SELECT p.key, b.place, sum(b.n)::bigint AS n
                  FROM points p CROSS JOIN LATERAL unnest(p.buckets) WITH ORDINALITY AS b(n, place)
                 GROUP BY p.key, b.place
            )
            SELECT p.key, sum(p.count)::bigint AS count, sum(p.value) AS total,
                   coalesce(sum(p.count) FILTER (WHERE p.failed), 0)::bigint AS failed,
                   (SELECT pb.bounds FROM points pb WHERE pb.key = p.key LIMIT 1) AS bounds,
                   (SELECT array_agg(pl.n ORDER BY pl.place) FROM places pl WHERE pl.key = p.key) AS buckets
              FROM points p
             GROUP BY p.key
             ORDER BY 2 DESC, 1
            """,
            {
                "name": name,
                "since": since,
                "attribute": attribute,
                "failed_attribute": failed_attribute,
                "failed_value": failed_value,
            },
        )
        return cursor.fetchall()


def last_value(conn: psycopg.Connection, name: str) -> tuple[datetime, float] | None:
    """A gauge's newest value and when it was written, or None if it never was."""
    row = conn.execute(
        "SELECT at, value FROM core.metric_point WHERE name = %s ORDER BY at DESC LIMIT 1", (name,)
    ).fetchone()
    if row is None:
        return None
    return row[0], row[1]


def last_written(conn: psycopg.Connection, service: str) -> datetime | None:
    """When a service last wrote a metric point: it was running then."""
    row = conn.execute("SELECT max(at) FROM core.metric_point WHERE service = %s", (service,)).fetchone()
    return row[0]


@dataclass(frozen=True)
class LoggedEvent:
    id: int
    at: datetime
    service: str
    level: str
    logger: str
    message: str
    exception: str | None
    trace_id: str | None


def recent_log_events(
    conn: psycopg.Connection, since: datetime, level: str | None = None, limit: int = 100
) -> list[LoggedEvent]:
    """Warnings and errors logged since `since`, newest first; only those of `level` when given."""
    with conn.cursor(row_factory=class_row(LoggedEvent)) as cursor:
        cursor.execute(
            "SELECT id, at, service, level, logger, message, exception, trace_id FROM core.log_event "
            "WHERE at > %(since)s AND (%(level)s::text IS NULL OR level = %(level)s) "
            "ORDER BY at DESC, id DESC LIMIT %(limit)s",
            {"since": since, "level": level, "limit": limit},
        )
        return cursor.fetchall()


def log_event_counts(conn: psycopg.Connection, since: datetime) -> dict[str, int]:
    """How many lines of each level were logged since `since`."""
    rows = conn.execute("SELECT level, count(*) FROM core.log_event WHERE at > %s GROUP BY level", (since,)).fetchall()
    counts = {}
    for level, count in rows:
        counts[level] = count
    return counts


def oldest_queued_since(conn: psycopg.Connection) -> datetime | None:
    """Since when the job that has waited longest in the queue (due, not running) has been due."""
    row = conn.execute(
        "SELECT min(greatest(created_at, coalesce(run_after, created_at))) FROM jobs.job "
        "WHERE status = 'queued' AND coalesce(run_after, created_at) <= now()"
    ).fetchone()
    return row[0]


@dataclass(frozen=True)
class SourceFreshness:
    code: str
    adapter: str
    enabled: bool
    last_sync: datetime | None
    last_transfer: datetime | None
    failed_transfers: int


def source_freshness(conn: psycopg.Connection) -> list[SourceFreshness]:
    with conn.cursor(row_factory=class_row(SourceFreshness)) as cursor:
        cursor.execute(
            "SELECT r.code, s.adapter, r.enabled, r.last_sync, r.last_transfer, r.failed_transfers "
            "FROM report.sources r JOIN core.source s ON s.code = r.code ORDER BY r.code"
        )
        return cursor.fetchall()

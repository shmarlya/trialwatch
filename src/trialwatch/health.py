"""Is TrialWatch well? What its admins see at /admin/health and what the worker emails them about, from
what TrialWatch records about itself in its own database (telemetry.py, db/health.py) and from its jobs,
spend and sources. It needs no other service: on a server without Grafana (Coolify) this is how admins
watch it. Coolify itself says when a container stops or restarts, and shows each one's log, memory and CPU.

Each check is a question with a yes or no and a line saying why. The worker asks them every few minutes
and emails the admins when one turns bad (alerts.py), except "the worker is alive", which only the page
can say: a stopped worker sends nothing (Coolify tells when its container stops).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg

from trialwatch.db import costs as costs_db
from trialwatch.db import health as health_db
from trialwatch.db import jobs as jobs_db
from trialwatch.sources import registry

WORKER_SILENT = timedelta(minutes=5)
QUEUE_WAIT = timedelta(hours=1)
SPEND_WARNING_SHARE = Decimal("0.8")
SERVER_ERRORS_WINDOW = timedelta(minutes=10)
# More than this share of the requests in the window failed with a server error
SERVER_ERRORS_SHARE = 0.01
ERRORS_WINDOW = timedelta(hours=1)
# A source not synced for this long missed its weekly refresh
SOURCE_STALE = timedelta(days=8)
# What the page can show: a window of time to add the numbers up over
WINDOWS = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}


@dataclass(frozen=True)
class Check:
    key: str
    title: str
    ok: bool
    detail: str
    # where an admin looks next
    link: str


def worker_alive(conn: psycopg.Connection, now: datetime) -> Check:
    """The worker writes its heartbeat gauge with each minute's numbers. Its value, not when it was written,
    says when the worker last beat: the thread that writes it goes on writing an old value every minute
    after the worker's loop and its job's heartbeat stopped."""
    last = health_db.last_value(conn, "trialwatch.worker.heartbeat")
    title = "The worker is alive"
    if last is None:
        return Check("worker", title, False, "it has never written its numbers here", "/admin/jobs")
    beat = datetime.fromtimestamp(last[1], UTC)
    silent = now - beat
    if silent > WORKER_SILENT:
        return Check("worker", title, False, f"last heard from {_ago(silent)} ago", "/admin/jobs")
    return Check("worker", title, True, f"last heard from {_ago(silent)} ago", "/admin/jobs")


def jobs_need_nobody(conn: psycopg.Connection) -> Check:
    count = jobs_db.needing_attention(conn)
    title = "No job needs attention"
    if count:
        return Check("jobs", title, False, f"{count} failed or held by the spending cap", "/admin/jobs?tab=attention")
    return Check("jobs", title, True, "none failed or held", "/admin/jobs?tab=attention")


def queue_moves(conn: psycopg.Connection, now: datetime) -> Check:
    since = health_db.oldest_queued_since(conn)
    title = "Queued jobs start within an hour"
    if since is not None and now - since > QUEUE_WAIT:
        return Check("queue", title, False, f"one has waited {_ago(now - since)}", "/admin/jobs?tab=queued")
    return Check("queue", title, True, "nothing has waited long", "/admin/jobs?tab=queued")


def spend_below_cap(conn: psycopg.Connection) -> Check:
    cap = costs_db.monthly_cap(conn)
    title = "Spend is below 80% of the cap"
    if cap is None:
        return Check("spend", title, True, "no cap is set", "/admin/spend")
    spent = costs_db.spend_totals(conn).this_month
    detail = f"${spent:,.2f} of ${cap:,.2f} this month"
    if spent >= cap * SPEND_WARNING_SHARE:
        return Check("spend", title, False, detail, "/admin/spend")
    return Check("spend", title, True, detail, "/admin/spend")


def few_server_errors(conn: psycopg.Connection, now: datetime) -> Check:
    found = health_db.distributions(
        conn, "trialwatch.http.duration", now - SERVER_ERRORS_WINDOW, "", "status_class", "5xx"
    )
    requests = 0
    failed = 0
    for row in found:
        requests += row.count
        failed += row.failed
    title = "Under 1% of requests fail with a server error"
    detail = f"{failed} of {requests} in the last {_ago(SERVER_ERRORS_WINDOW)}"
    if failed and failed > requests * SERVER_ERRORS_SHARE:
        return Check("server_errors", title, False, detail, "/admin/health#requests")
    return Check("server_errors", title, True, detail, "/admin/health#requests")


def no_errors_logged(conn: psycopg.Connection, now: datetime) -> Check:
    counts = health_db.log_event_counts(conn, now - ERRORS_WINDOW)
    errors = counts.get("ERROR", 0) + counts.get("CRITICAL", 0)
    title = "No error logged in the last hour"
    if errors:
        return Check("errors", title, False, f"{errors} logged", "/admin/health#log")
    return Check("errors", title, True, "none logged", "/admin/health#log")


def sources_fresh(conn: psycopg.Connection, now: datetime) -> Check:
    stale = []
    for source in health_db.source_freshness(conn):
        # a source without a list (manual: what people upload) is never synced
        if not source.enabled or not registry.adapter_class(source.adapter).lists:
            continue
        if source.last_sync is None or now - source.last_sync > SOURCE_STALE:
            stale.append(source.code)
    title = "Every source was synced in the last 8 days"
    if stale:
        return Check("sources", title, False, "not synced: " + ", ".join(stale), "/sources")
    return Check("sources", title, True, "all synced", "/sources")


def checks(conn: psycopg.Connection, now: datetime) -> list[Check]:
    return [
        worker_alive(conn, now),
        jobs_need_nobody(conn),
        queue_moves(conn, now),
        spend_below_cap(conn),
        few_server_errors(conn, now),
        no_errors_logged(conn, now),
        sources_fresh(conn, now),
    ]


# --- numbers for the page ----------------------------------------------------------------------------


def percentile(bounds: list[float], buckets: list[int], share: float = 0.95) -> float | None:
    """The upper bound of the bucket that holds this share of what a histogram measured (its 95th
    percentile is at most this); None when nothing was measured, inf when it is above every bound."""
    total = sum(buckets)
    if total == 0:
        return None
    needed = share * total
    running = 0
    for place, count in enumerate(buckets):
        running += count
        if running >= needed:
            if place < len(bounds):
                return bounds[place]
            return float("inf")
    return float("inf")


@dataclass(frozen=True)
class Timing:
    """Requests (or searches) of one kind over a window: how many, how many failed, mean and 95th
    percentile in seconds."""

    key: str
    count: int
    failed: int
    mean: float
    p95: float | None


def timings(
    conn: psycopg.Connection,
    name: str,
    since: datetime,
    attribute: str,
    failed_attribute: str = "",
    failed_value: str = "",
) -> list[Timing]:
    found = []
    for row in health_db.distributions(conn, name, since, attribute, failed_attribute, failed_value):
        mean = row.total / row.count if row.count else 0.0
        p95 = percentile(row.bounds, row.buckets)
        found.append(Timing(row.key, row.count, row.failed, mean, p95))
    return found


def all_together(rows: list[Timing]) -> Timing | None:
    """The rows as one, the 95th percentile left out (it doesn't add up)."""
    if not rows:
        return None
    count = 0
    failed = 0
    total = 0.0
    for row in rows:
        count += row.count
        failed += row.failed
        total += row.mean * row.count
    mean = total / count if count else 0.0
    return Timing("all", count, failed, mean, None)


def _ago(span: timedelta) -> str:
    minutes = span.total_seconds() / 60
    if minutes < 1:
        return "under a minute"
    if minutes < 90:
        return f"{minutes:.0f} min"
    hours = minutes / 60
    if hours < 48:
        return f"{hours:.0f} h"
    return f"{hours / 24:.0f} days"

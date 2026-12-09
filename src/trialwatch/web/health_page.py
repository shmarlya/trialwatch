"""/admin/health, for admins: is TrialWatch well (the health checks the worker also emails about), and
what it recorded about itself over a window of time: requests by route, searches, model calls, jobs,
records fetched, and the warnings and errors it logged (trialwatch.health, telemetry.py). Everything
comes from its own database, so it works on a server without Grafana (Coolify)."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from trialwatch import db, health
from trialwatch.db import auth as auth_db
from trialwatch.db import health as health_db
from trialwatch.web.deps import TEMPLATES, Requires

router = APIRouter()
# The log lines the page lists, newest first
LOG_LINES_SHOWN = 100
LOG_LEVELS = ("WARNING", "ERROR")


def seconds(value: float | None) -> str:
    """A duration as the page shows it; the 95th percentile is "at most" its bucket's bound."""
    if value is None:
        return "–"
    if value == float("inf"):
        return "> 2 h"
    if value < 1:
        return f"{value * 1000:.0f} ms"
    return f"{value:.1f} s"


TEMPLATES.env.globals["seconds"] = seconds


@router.get("/admin/health", response_class=HTMLResponse)
def health_page(
    request: Request,
    window: str = "24h",
    level: str = "",
    user: auth_db.User = Depends(Requires("ops.view")),
) -> HTMLResponse:
    if window not in health.WINDOWS:
        window = "24h"
    chosen_level = level if level in LOG_LEVELS else None
    now = datetime.now(UTC)
    since = now - health.WINDOWS[window]
    with db.connect_system() as conn:
        checks = health.checks(conn, now)
        routes = health.timings(conn, "trialwatch.http.duration", since, "route", "status_class", "5xx")
        searches = health.timings(conn, "trialwatch.search.duration", since, "outcome")
        jobs = health.timings(conn, "trialwatch.jobs.duration", since, "kind", "status", "failed")
        model_calls = health_db.totals(conn, "trialwatch.llm.calls", since, "outcome")
        model_costs = health_db.totals(conn, "trialwatch.llm.cost", since, "model")
        fetches = health_db.totals(conn, "trialwatch.source.fetches", since, "outcome")
        log_counts = health_db.log_event_counts(conn, since)
        log_lines = health_db.recent_log_events(conn, since, chosen_level, LOG_LINES_SHOWN)
        web_last = health_db.last_written(conn, "trialwatch-web")
        worker_last = health_db.last_written(conn, "trialwatch-worker")
    context = {
        "window": window,
        "windows": health.WINDOWS,
        "level": level,
        "checks": checks,
        "bad": [check for check in checks if not check.ok],
        "routes": routes,
        "requests": health.all_together(routes),
        "searches": searches,
        "jobs": jobs,
        "model_calls": model_calls,
        "model_costs": model_costs,
        "fetches": fetches,
        "log_counts": log_counts,
        "log_lines": log_lines,
        "web_last": web_last,
        "worker_last": worker_last,
    }
    return TEMPLATES.TemplateResponse(request, "admin_health.html", context)

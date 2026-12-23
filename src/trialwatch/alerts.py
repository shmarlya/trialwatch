"""The worker's alerts: every few minutes it asks the health checks (trialwatch.health) and emails the
admins (TRIALWATCH_ALERT_EMAIL) when one turns bad, once, and again only after it was good in between.
"Jobs need attention" also emails each time more jobs fail or are held. The worker can't say it has
stopped itself: Coolify (or `docker compose ps`) does, and /admin/health shows when it was last heard from.

Without TRIALWATCH_ALERT_EMAIL and TRIALWATCH_SMTP_URL nothing is sent; the checks are still logged as
warnings when they turn bad, so /admin/health lists them.
"""

import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import unquote, urlsplit

import psycopg

from trialwatch import config, health
from trialwatch.db import jobs as jobs_db

# Not emailed: the worker that would send it is the one that stopped
NOT_EMAILED = ("worker",)
SMTP_TIMEOUT_SECONDS = 20

log = logging.getLogger("trialwatch.alerts")


@dataclass
class Watch:
    """What the worker remembers between two looks: which checks were bad, and how many jobs needed
    attention. A restarted worker starts as if all were well, so it emails what is bad once more."""

    bad: set[str] = field(default_factory=set)
    jobs_needing_attention: int = 0


def newly_bad(watch: Watch, found: list[health.Check], jobs_needing_attention: int) -> list[health.Check]:
    """The checks that turned bad since the last look (and "jobs" when more jobs need attention); `watch`
    is updated to this look."""
    turned_bad = []
    for check in found:
        if check.key in NOT_EMAILED:
            continue
        if check.ok:
            watch.bad.discard(check.key)
            continue
        more_jobs = check.key == "jobs" and jobs_needing_attention > watch.jobs_needing_attention
        if check.key not in watch.bad or more_jobs:
            turned_bad.append(check)
        watch.bad.add(check.key)
    watch.jobs_needing_attention = jobs_needing_attention
    return turned_bad


def message(turned_bad: list[health.Check], site: str) -> EmailMessage:
    email = EmailMessage()
    titles = [check.title.lower() for check in turned_bad]
    email["Subject"] = "TrialWatch: not so: " + "; ".join(titles)
    lines = ["A health check of TrialWatch turned bad:", ""]
    for check in turned_bad:
        lines.append(f"- {check.title}: no, {check.detail}")
        lines.append(f"  {site}{check.link}")
    lines.append("")
    lines.append(f"Everything TrialWatch knows about its health: {site}/admin/health")
    email.set_content("\n".join(lines))
    return email


def send(email: EmailMessage, url: str, recipients: list[str], sender: str | None) -> None:
    """Send through the mail server TRIALWATCH_SMTP_URL names (smtps:// TLS, smtp:// STARTTLS)."""
    parts = urlsplit(url)
    user = unquote(parts.username) if parts.username else None
    password = unquote(parts.password) if parts.password else None
    if sender is None:
        sender = user
    if sender is None:
        raise ValueError("no sender: set TRIALWATCH_ALERT_FROM, or a user name in TRIALWATCH_SMTP_URL")
    email["From"] = sender
    email["To"] = ", ".join(recipients)
    context = ssl.create_default_context()
    if parts.scheme == "smtps":
        port = parts.port if parts.port else 465
        server = smtplib.SMTP_SSL(parts.hostname, port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
    elif parts.scheme == "smtp":
        port = parts.port if parts.port else 587
        server = smtplib.SMTP(parts.hostname, port, timeout=SMTP_TIMEOUT_SECONDS)
    else:
        raise ValueError(f"TRIALWATCH_SMTP_URL must start with smtps:// or smtp://, not {parts.scheme}://")
    with server:
        if parts.scheme == "smtp":
            server.starttls(context=context)
        if user is not None:
            server.login(user, password)
        server.send_message(email)


def look(conn: psycopg.Connection, watch: Watch, now: datetime, site: str) -> list[health.Check]:
    """Ask the checks; log a warning for each that turned bad and email them, when email is set up.
    Returns those that turned bad. Failing to send is logged: it must not stop the worker."""
    found = health.checks(conn, now)
    jobs_before = watch.jobs_needing_attention
    turned_bad = newly_bad(watch, found, jobs_db.needing_attention(conn))
    if not turned_bad:
        return turned_bad
    for check in turned_bad:
        log.warning("health check turned bad: %s: no, %s", check.title, check.detail)
    recipients = config.alert_recipients()
    url = config.smtp_url()
    if not recipients or url is None:
        return turned_bad
    try:
        send(message(turned_bad, site), url, recipients, config.alert_sender())
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        log.warning("could not email the alert to %s (%s): trying again at the next look", ", ".join(recipients), exc)
        forget_sent(watch, turned_bad, jobs_before)
    return turned_bad


def forget_sent(watch: Watch, unsent: list[health.Check], jobs_before: int) -> None:
    """The watch as if these checks were not seen bad yet: their email could not be sent, so the next
    look sends it."""
    for check in unsent:
        watch.bad.discard(check.key)
    watch.jobs_needing_attention = jobs_before


def site_address() -> str:
    """The site's address for links in the email: its first name in TRIALWATCH_HOSTS."""
    hosts = config.extra_hosts()
    if hosts:
        return f"https://{hosts[0]}"
    return "http://127.0.0.1:8010"

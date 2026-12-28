"""The worker (`trialwatch worker`): runs queued jobs one at a time, tries failed ones again later,
starts the jobs schedules make, and puts held jobs back in the queue when the spending cap allows.

One job at a time: CTIS asks for polite, one-at-a-time requests, and a source or check run is read by
one process at a time anyway (advisory locks). Several workers can run (each takes a different job),
but one is enough.

Each job runs on a connection of its own, as whoever created it (a person, or trialwatch), with the
session's trialwatch.job naming the job, so the runs and billed calls it makes record it. The worker's
own connection (as trialwatch) keeps the queue: claims, progress lines, heartbeats, outcomes. While a
job runs, a heartbeat thread says it is alive; a job whose worker died (no heartbeat for STALLED) has
lost its attempt and is queued again by whichever worker looks next.

A job whose model calls go in a Message Batch (ADR-009) does not keep the worker while Anthropic answers:
it waits (status waiting), and housekeeping asks Anthropic about its batch now and then (soon at first,
then less often) and queues it again once the batch has ended, to go on from its answers. A waiting job
cancelled by a person has its batch cancelled at Anthropic; the answers it got are still recorded.

A job that stops moving (no progress line or beat for TRIALWATCH_STUCK_MINUTES: a read or a query that
never returns) is not kept alive by its heartbeat: the worker logs where it was and exits, so the
container's restart policy starts a fresh one, and the job, requeued after STALLED, resumes where it
was. A lost database connection is opened again (the queue's, the heartbeat's) rather than ending the
worker; the job's own fails its attempt, which is tried again later.
"""

import logging
import os
import socket
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import anthropic
import psycopg
from opentelemetry.trace import StatusCode

from trialwatch import alerts, config, db, llm, progress, telemetry
from trialwatch.auth import sessions
from trialwatch.db import auth as auth_db
from trialwatch.db import batches as batches_db
from trialwatch.db import core
from trialwatch.db import costs as costs_db
from trialwatch.db import feedback as feedback_db
from trialwatch.db import health as health_db
from trialwatch.db import jobs as jobs_db
from trialwatch.db import reports as reports_db
from trialwatch.db.jobs import Job
from trialwatch.jobs import PRIORITY_AUTOMATIC, currency, reference, steps, tasks
from trialwatch.jobs.retry import PermanentError, backoff
from trialwatch.jobs.steps import JobContext, Outcome

HEARTBEAT = timedelta(seconds=30)
STALLED = timedelta(minutes=5)
# How often the worker looks for due schedules, stalled jobs and held jobs it may resume
HOUSEKEEPING = timedelta(minutes=1)
# How often it forgets what is kept for a while only, and how long: ended jobs' progress lines
PURGE = timedelta(days=1)
JOB_LINES_KEPT = timedelta(days=90)
# What TrialWatch records about itself (telemetry.py): each minute's numbers, and its warnings and errors
METRIC_POINTS_KEPT = timedelta(days=90)
LOG_EVENTS_KEPT = timedelta(days=30)
# How often it asks the health checks and emails the admins about those that turned bad (alerts.py)
ALERTS = timedelta(minutes=5)
# How long it sleeps when nothing is queued
IDLE = 5.0
LONGEST_ERROR = 4000
# The longest a statement of a job may run: a query that never returns fails its attempt instead
STATEMENT_TIMEOUT = timedelta(minutes=15)
# The longest pause before connecting again to a database that went away
LONGEST_RECONNECT_WAIT = 60.0
# How often a waiting job's batch is asked about: often while it is young (most end within the hour),
# then less often
BATCH_CHECK_SOON = timedelta(minutes=2)
BATCH_CHECK_LATER = timedelta(minutes=10)
BATCH_YOUNG = timedelta(minutes=30)

log = logging.getLogger("trialwatch.worker")


def worker_name() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


@contextmanager
def job_connection(job: Job) -> Iterator[psycopg.Connection]:
    """The job's own connection: as whoever created it, naming the job for the runs it starts."""
    kind = "person"
    if job.actor == db.SYSTEM_ACTOR:
        kind = "process"
    with db.connect(actor=job.actor, actor_kind=kind) as conn:
        core.act_as(conn, job.actor, kind)
        jobs_db.work_for_job(conn, job.id)
        jobs_db.limit_statements(conn, STATEMENT_TIMEOUT)
        yield conn


def stop_stuck_worker() -> None:
    """What the watchdog does with a stuck job: end this process at once (a stuck thread can't be
    stopped from outside); the container's restart policy starts a new worker. What it recorded first,
    the error saying why included, goes to the database (os._exit skips the exporter's own last write)."""
    telemetry.flush()
    os._exit(1)


class Heartbeat:
    """Says the job is alive every HEARTBEAT, on a connection of its own (opened again if it is lost),
    until stopped; unless the job has not moved for `stuck` (progress.beat), then it says nothing more
    and calls `on_stuck` (by default, ends the worker)."""

    def __init__(
        self,
        job_id: int,
        worker: str,
        stuck: timedelta | None = None,
        on_stuck: Callable[[], None] = stop_stuck_worker,
        every: timedelta = HEARTBEAT,
    ) -> None:
        self.job_id = job_id
        self.worker = worker
        if stuck is None:
            stuck = timedelta(minutes=config.stuck_minutes())
        self.stuck = stuck
        self.on_stuck = on_stuck
        self.every = every
        # the database session the heartbeat writes from (tests end it to see it come back)
        self.backend_pid: int | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, name=f"heartbeat-{job_id}", daemon=True)

    def __enter__(self) -> "Heartbeat":
        progress.start_counting()
        progress.beat(f"job {self.job_id} started")
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _beat(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                with db.connect_system() as conn:
                    self.backend_pid = conn.info.backend_pid
                    failures = 0
                    while not self._stop.wait(self.every.total_seconds()):
                        if self._is_stuck():
                            return
                        jobs_db.heartbeat(conn, self.job_id, self.worker, progress.counted())
                        # the worker itself is alive too, while a long job runs
                        telemetry.heartbeat()
                        # and the reports count what changed meanwhile (staff edits, the job's own
                        # writes), not only once the job ends: it may run for hours
                        refresh_reports(conn)
                return
            except psycopg.Error as exc:  # the database went away: try again, the job may still finish
                failures += 1
                wait = min(LONGEST_RECONNECT_WAIT, 2.0**failures)
                log.warning("heartbeat of job %s lost the database (%s): connecting again in %.0f s",
                            self.job_id, exc, wait)
                if self._stop.wait(wait):
                    return
            except Exception:  # a missed heartbeat only means another worker may take the job over later
                log.exception("heartbeat of job %s stopped", self.job_id)
                return

    def _is_stuck(self) -> bool:
        seconds, what = progress.since_last_beat()
        if seconds < self.stuck.total_seconds():
            return False
        log.error("job %s has not moved for %.0f min (last: %s): stopping the worker, the job will be "
                  "queued again", self.job_id, seconds / 60, what)
        self.on_stuck()
        return True


def _short(text: str) -> str:
    if len(text) <= LONGEST_ERROR:
        return text
    return text[:LONGEST_ERROR] + " …"


def failures_text(failed: dict[str, str]) -> str:
    listed = []
    for item, error in failed.items():
        listed.append(f"{item}: {error}")
    return _short(f"{len(failed)} failed: " + "; ".join(listed))


def run_one(queue: psycopg.Connection, job: Job, worker: str) -> str:
    """Run a claimed job's attempt and record how it went; returns the job's status after. The attempt
    is one trace (span jobs.run), which the job's page names."""
    started = time.monotonic()
    with telemetry.tracer.start_as_current_span("jobs.run") as span:
        span.set_attribute("trialwatch.job.id", job.id)
        span.set_attribute("trialwatch.job.kind", job.kind)
        span.set_attribute("trialwatch.job.attempt", job.attempts)
        trace_id = telemetry.trace_id()
        if trace_id is not None:
            jobs_db.set_trace_id(queue, job.id, trace_id)
        status = _attempt(queue, job, worker)
        span.set_attribute("trialwatch.job.status", status)
        if status in ("failed", "partial", "queued"):
            span.set_status(StatusCode.ERROR, f"the attempt failed; the job is {status}")
    labels = {"kind": job.kind, "status": status}
    telemetry.jobs_finished.add(1, labels)
    telemetry.jobs_duration.record(time.monotonic() - started, labels)
    return status


def _attempt(queue: psycopg.Connection, job: Job, worker: str) -> str:
    task = tasks.TASKS.get(job.kind)
    ctx = JobContext(queue, job, capped=task is not None and task.capped)
    ctx.add(f"attempt {job.attempts} of {job.max_attempts} on {worker}")
    outcome = None
    error = None
    permanent = False
    try:
        with Heartbeat(job.id, worker), job_connection(job) as conn:
            problem = tasks.problem(job.kind, job.params)
            if problem is not None:
                raise PermanentError(problem)
            outcome = task.run(ctx, conn, job.params)
    except PermanentError as exc:
        error = str(exc)
        permanent = True
    except Exception as exc:  # anything else may pass (a network error, a busy source): tried again
        error = f"{type(exc).__name__}: {exc}"
        ctx.add(traceback.format_exc())
    return _record(queue, ctx, job, outcome, error, permanent, worker)


def _record(
    queue: psycopg.Connection,
    ctx: JobContext,
    job: Job,
    outcome: Outcome | None,
    error: str | None,
    permanent: bool,
    worker: str = "worker",
) -> str:
    result = job.result
    if ctx.kept_result is not None:
        # a batched run's state kept during the attempt: a failed attempt is tried again from it
        result = ctx.kept_result
    failures = {}
    if outcome is not None:
        result = outcome.result
        # what another attempt can't fix is shown with the rest, but fails nothing (Outcome)
        failures = {**outcome.failed, **outcome.faults, **outcome.left}
    jobs_db.record_attempt(queue, job.id, failures, progress.counted())
    if ctx.cancelled:
        result = _with_currency(queue, ctx, job, result, worker)
        jobs_db.finish(queue, job.id, "cancelled", result, "cancelled by a person")
        ctx.add("cancelled")
        return "cancelled"
    if ctx.hold_reason is not None and error is None:
        if job.automatic:
            # TrialWatch's own job stops at the cap, it is not held until the cap allows (ADR-010): what it
            # did not reach is named in the next currency report, and the next refresh does it
            reason = f"stopped: {ctx.hold_reason.removeprefix('held: ')}"
            result = _with_currency(queue, ctx, job, result, worker)
            jobs_db.finish(queue, job.id, "failed", result, reason)
            ctx.add(reason)
            return "failed"
        jobs_db.hold(queue, job.id, result, ctx.hold_reason)
        return "held"
    if outcome is not None and outcome.waiting is not None and error is None:
        waiting = outcome.waiting
        jobs_db.wait(queue, job.id, waiting.batch_id, result, BATCH_CHECK_SOON)
        ctx.add(f"waiting: Anthropic answers {waiting.requests} requests in batch {waiting.provider_batch_id} "
                f"(round {waiting.round}), at batch prices; the job goes on when it has ended (within 24 hours)")
        return "waiting"
    # the step failed as a whole (it raised, or said so: Outcome.broken): failed once no attempt is left.
    # It ran, but items failed: partial at the end. What could not be read fails nothing: a note says it.
    whole = error is not None or (outcome is not None and outcome.broken is not None)
    if error is None and outcome is not None and outcome.broken is not None:
        error = outcome.broken
    if error is None and outcome is not None and outcome.failed:
        error = failures_text(outcome.failed)
    if error is None or permanent or job.attempts >= job.max_attempts:
        # it ends here, whichever way
        result = _with_currency(queue, ctx, job, result, worker)
    if error is None:
        if outcome is not None and outcome.left:
            note = not_read_text(outcome.left)
            result = {**result, "note": note}
            ctx.add(note)
        if outcome is not None and outcome.faults:
            text = failures_text(outcome.faults)
            jobs_db.finish(queue, job.id, "partial", result, text)
            ctx.add(f"partial: {text}")
            return "partial"
        jobs_db.finish(queue, job.id, "succeeded", result)
        ctx.add("succeeded")
        return "succeeded"
    ctx.add(f"failed: {error}")
    if permanent or job.attempts >= job.max_attempts:
        status = "partial"
        if whole:
            status = "failed"
        jobs_db.finish(queue, job.id, status, result, error)
        if status == "partial":
            ctx.add(f"partial: {len(failures)} items did not succeed")
        return status
    delay = backoff(job.attempts)
    jobs_db.try_later(queue, job.id, delay, result, error)
    ctx.add(f"tried again in {_minutes(delay)}")
    return "queued"


def not_read_text(left: dict[str, str]) -> str:
    """What a job could not read, counted: files (a transfer names one "KEY/file …") and trials."""
    files = 0
    for name in left:
        if name.startswith("ocr, ") or "/" in name:
            files += 1
    trials = len(left) - files
    counts = []
    if files:
        counts.append(f"{files} {'file' if files == 1 else 'files'}")
    if trials:
        counts.append(f"{trials} {'trial' if trials == 1 else 'trials'}")
    return f"{' and '.join(counts)} could not be read. Nothing to do: the next weekly run tries again."


def _with_currency(
    queue: psycopg.Connection, ctx: JobContext, job: Job, result: dict | None, worker: str
) -> dict | None:
    """A refresh's check or tagging job ending for good, whichever way (done, stopped at the cap, failed,
    cancelled): its result with the refresh's currency report when it is the refresh's last job to end
    (jobs/currency.py); else as it is."""
    if job.kind not in ("check", "annotate") or not job.automatic or not job.params.get("since"):
        return result
    with_report = dict(result or {})
    try:
        # it may take minutes over every trial: the job beats on meanwhile, so no worker takes it for dead
        with Heartbeat(job.id, worker):
            currency.write_if_last(ctx, queue, job.params, with_report)
    except Exception as exc:  # the report never keeps the job from ending as it did
        ctx.add(f"the currency report could not be written: {type(exc).__name__}: {exc}")
        log.exception("currency report of job %s", job.id)
        return result
    return with_report


def _minutes(delay: timedelta) -> str:
    minutes = delay.total_seconds() / 60
    if minutes < 90:
        return f"{minutes:.0f} min"
    return f"{minutes / 60:.1f} h"


def purge(queue: psycopg.Connection) -> None:
    """Forget what is kept for a while only: progress lines of jobs ended JOB_LINES_KEPT ago (the job
    and its result stay), and ended sign-in sessions."""
    forgotten = jobs_db.forget_lines(queue, JOB_LINES_KEPT)
    auth_db.drop_expired_sessions(queue, sessions.now() - sessions.IDLE)
    if forgotten:
        log.info("forgot %s progress lines of jobs ended %s days ago", forgotten, JOB_LINES_KEPT.days)
    points, log_events = health_db.forget(queue, METRIC_POINTS_KEPT, LOG_EVENTS_KEPT)
    if points or log_events:
        log.info("forgot %s metric points and %s logged warnings and errors", points, log_events)


def housekeeping(queue: psycopg.Connection) -> None:
    """Queue again the jobs of dead workers, start the jobs of due schedules, wake the jobs whose batch was
    answered, and resume held jobs once the spending cap leaves room for them (a new month, or a raised or
    removed cap; a batched job held for its next batch's estimate needs room for that estimate)."""
    stalled = jobs_db.requeue_stalled(queue, STALLED)
    if stalled:
        log.warning("jobs whose worker stopped, queued again or failed: %s", stalled)
    start_due_schedules(queue)
    wake_answered(queue)
    resumed = jobs_db.resume_held(queue, cap_room(queue))
    if resumed:
        log.info("held jobs resumed: %s", resumed)
    # what visitors wrote about themselves is deleted 12 months after their report was closed (ADR-014)
    erased = feedback_db.erase_old(queue)
    if erased:
        log.info("deleted the senders' details of %s old reports", erased)
    # what changed while no job ran (a merge, a check run from the command line) reaches the reports within
    # a minute; while a job runs, its heartbeat does this
    refresh_reports(queue)


def refresh_reports(conn: psycopg.Connection) -> None:
    """Work out again what the public reports count, if something they count changed (db/reports.py): after
    each job, in housekeeping, and with a running job's heartbeat. A failure leaves the change noted, for the
    next time; only a lost connection is raised (the caller connects again). Any other error (out of memory,
    a full disk, a deadlock: psycopg's OperationalError too) must not keep the worker from its jobs."""
    try:
        if reports_db.stale(conn) and reports_db.refresh(conn):
            log.info("the reports' counts are worked out again")
    except psycopg.Error as exc:
        if conn.closed or conn.broken:
            raise
        log.warning("could not work out the reports' counts again (%s)", exc)


def watch_health(watch: alerts.Watch) -> None:
    """Email the admins about the health checks that turned bad (alerts.py), on a connection of its own.
    Nothing here may stop the worker: any error is logged, and the next look tries again."""
    try:
        with db.connect_system() as conn:
            alerts.look(conn, watch, datetime.now(UTC), alerts.site_address())
    except Exception:
        log.warning("could not ask the health checks", exc_info=True)


class HealthWatch:
    """Asks the health checks every ALERTS in a thread of its own (`trialwatch worker` starts it), so they
    are asked while a job of several hours runs too, and remembers which were bad across the main loop's
    reconnections: one email per check until it was good in between."""

    def __init__(self, every: timedelta = ALERTS) -> None:
        self.every = every
        self.watch = alerts.Watch()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="health-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            watch_health(self.watch)
            self._stop.wait(self.every.total_seconds())


def cap_room(queue: psycopg.Connection) -> Decimal | None:
    """What the monthly cap leaves this month (what was recorded, and batches sent and not answered yet,
    taken off), or None without a cap."""
    cap = costs_db.monthly_cap(queue)
    if cap is None:
        return None
    return cap - costs_db.spent_this_month(queue) - batches_db.in_flight_usd(queue)


# Errors that say a batch will never be found with this key: the job waiting on it fails at once
BATCH_GONE = (anthropic.NotFoundError, anthropic.AuthenticationError, anthropic.PermissionDeniedError)


def wake_answered(queue: psycopg.Connection, client: llm.MessagesClient | None = None) -> list[int]:
    """Ask Anthropic about the batches of waiting jobs that are due: queue each job whose batch has ended,
    ask again later about the others. A cancelled job's batch, and one past the longest a batch takes, is
    cancelled at Anthropic, which then ends it. A job whose batch can't be found with this key (or can't
    be reached for a day past the longest) fails, and a cancelled one whose batch can't be reached ends
    cancelled: a job never waits for ever. Returns the jobs queued."""
    due = jobs_db.waiting_due(queue)
    if not due:
        return []
    if client is None:
        client = steps.anthropic_client()
    woken = []
    for waiting in due:
        try:
            ended = _batch_ended(queue, client, waiting)
        except Exception as exc:  # Anthropic, the network or its key
            _cannot_ask(queue, waiting, exc)
            continue
        if ended:
            if jobs_db.wake(queue, waiting.job_id, waiting.llm_batch_id):
                woken.append(waiting.job_id)
            continue
        if _age(waiting) > timedelta(seconds=2 * llm.BATCH_LONGEST):
            jobs_db.end_waiting(queue, waiting.job_id, "failed",
                                f"batch {waiting.provider_batch_id} has not ended {_age(waiting)} after it was sent")
            continue
        jobs_db.check_later(queue, waiting.job_id, _next_check(waiting))
    if woken:
        log.info("jobs whose batch was answered, queued again: %s", woken)
    return woken


def _cannot_ask(queue: psycopg.Connection, waiting: jobs_db.WaitingJob, exc: Exception) -> None:
    """Anthropic could not be asked about a waiting job's batch: ask again later, unless it never will be."""
    error = f"batch {waiting.provider_batch_id} could not be reached: {type(exc).__name__}: {exc}"
    log.warning("job %s: %s", waiting.job_id, error)
    if waiting.cancel_requested:
        jobs_db.end_waiting(queue, waiting.job_id, "cancelled", f"cancelled by a person; {error}")
        return
    if isinstance(exc, BATCH_GONE) or _age(waiting) > timedelta(seconds=2 * llm.BATCH_LONGEST):
        jobs_db.end_waiting(queue, waiting.job_id, "failed", error)
        return
    jobs_db.check_later(queue, waiting.job_id, BATCH_CHECK_LATER)


def _batch_ended(queue: psycopg.Connection, client: llm.MessagesClient, waiting: jobs_db.WaitingJob) -> bool:
    state = llm.batch_state(client, waiting.provider_batch_id)
    batches_db.set_counts(queue, waiting.llm_batch_id, state.counts(), state.ended)
    if state.ended:
        return True
    # cancelled by a person, or past the longest a batch takes: Anthropic stops it and ends it, and its
    # unanswered requests come back canceled (sent again, if the job goes on)
    too_old = _age(waiting).total_seconds() > llm.BATCH_LONGEST
    if state.status == "in_progress" and (waiting.cancel_requested or too_old):
        llm.cancel_batch(client, waiting.provider_batch_id)
    return False


def _age(waiting: jobs_db.WaitingJob) -> timedelta:
    return datetime.now(UTC) - waiting.submitted_at


def _next_check(waiting: jobs_db.WaitingJob) -> timedelta:
    if _age(waiting) < BATCH_YOUNG:
        return BATCH_CHECK_SOON
    return BATCH_CHECK_LATER


def start_due_schedules(queue: psycopg.Connection) -> list[int]:
    """Add a job for each schedule whose time has come; returns the jobs added."""
    started = []
    while True:
        with queue.transaction():
            schedule = jobs_db.take_due_schedule(queue)
            if schedule is None:
                return started
            max_attempts = tasks.TASKS[schedule.kind].max_attempts
            job_id = jobs_db.enqueue(
                queue,
                schedule.kind,
                schedule.params,
                max_attempts=max_attempts,
                automatic=True,
                schedule_id=schedule.id,
                priority=PRIORITY_AUTOMATIC,
            )
        log.info("schedule %s started job %s", schedule.name, job_id)
        started.append(job_id)


def queue_missing_reference() -> int | None:
    """When the worker starts: a job to load GeoNames or MeSH if either is missing (jobs/reference.py).
    A database not up yet is no reason to stop here: the worker's loop waits for it, and the next start
    looks again."""
    try:
        with db.connect_system() as queue:
            return reference.queue_if_missing(queue, tasks.TASKS[reference.KIND].max_attempts)
    except psycopg.OperationalError as exc:
        log.warning("could not see whether reference data is missing (%s)", exc)
        return None


def run(once: bool = False, should_stop: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """Work until stopped (Ctrl-C), or with `once` until the queue is empty. Returns the jobs run.
    A lost database is connected to again, after a growing pause (a job it was recording is queued
    again once its heartbeat lapses); `sleep` waits it out (tests give their own)."""
    worker = worker_name()
    ran = [0]
    failures = 0
    while True:
        try:
            with db.connect_system() as queue:
                failures = 0
                _work(queue, worker, once, should_stop, ran)
                return ran[0]
        except psycopg.OperationalError as exc:
            if once:
                raise
            failures += 1
            wait = min(LONGEST_RECONNECT_WAIT, 2.0**failures)
            log.warning("the worker lost the database (%s): connecting again in %.0f s", exc, wait)
            sleep(wait)


def _work(queue: psycopg.Connection, worker: str, once: bool, should_stop: Callable[[], bool] | None,
          ran: list[int]) -> None:
    """The worker's loop on one queue connection: housekeeping, then the next job, until stopped."""
    last_housekeeping = None
    last_purge = None
    while True:
        if should_stop is not None and should_stop():
            return
        telemetry.heartbeat()
        now = time.monotonic()
        if last_housekeeping is None or now - last_housekeeping >= HOUSEKEEPING.total_seconds():
            housekeeping(queue)
            last_housekeeping = now
        if last_purge is None or now - last_purge >= PURGE.total_seconds():
            purge(queue)
            last_purge = now
        job = jobs_db.claim_next(queue, worker)
        if job is None:
            if once:
                return
            time.sleep(IDLE)
            continue
        log.info("job %s (%s) attempt %s", job.id, job.kind, job.attempts)
        status = run_one(queue, job, worker)
        log.info("job %s: %s", job.id, status)
        refresh_reports(queue)
        ran[0] += 1

"""The refresh (a job of kind refresh, started by the refresh schedule as TrialWatch itself): one workflow
for every trial, whatever happened to it before, so that afterwards every trial is current with its source,
its documents and TrialWatch's code, prompts and requirement sets (ADR-010). One job, step after step,
each the same step a job of its own kind runs (jobs/steps.py):

1. sync every switched-on source that has a list
2. transfer every trial each source lists: its record fetched again (a status the list's date misses is
   caught), each document downloaded when its version is new or missing; a trial that failed before is
   tried again like any other (nothing is left out as stuck)
3. OCR every file of the kinds the check reads that OCR has not looked at, however long it takes
4. tag every recruiting trial for patient search, and
5. check every trial ready for a check: with today's code, prompt, requirement set and setup. A request
   the model was already asked, exactly, is answered from its recorded call (llm.RecordedAnswers), so a
   trial whose evidence and questions did not change costs nothing; a judgement that comes out the same
   is confirmed (checks.confirmation) instead of saved again, a different one is saved and published.
6. ask for the 24 items of Annex IV, the same way, in every trial with a results summary; only when a
   monthly spending limit is set (/admin/spend).

Nothing is skipped because of an earlier result: no "left to a person", no "stuck", no waiting for OCR,
no "nothing changed". What stays out, and why, is in the currency report the check job writes when it
ends (jobs/currency.py): every trial not current, by reason.

Steps 4 to 6 call a paid model only for what changed. When their setup sends calls in Message Batches
(ADR-009), the refresh queues a tagging job and two check jobs (every trial, `reuse`), which wait on their
batches while the worker goes on; one still open from an earlier refresh fails this step, loudly (it
should never be: batches end within 24 hours). The monthly spending cap is not ignored: when it is reached,
the job that reaches it stops at once (it is not held until the cap allows), and what it did not reach is
not current in the report. A step that fails does not stop the others: its failure fails the attempt, and
the refresh is tried again later. Each step picks its work from what is stored now, so a new attempt
carries on where the last one stopped.
"""

import traceback
from collections.abc import Callable
from datetime import UTC, datetime

import psycopg


from trialwatch.checks import requirements as requirement_sets
from trialwatch.checks import settings as check_settings
from trialwatch.db import core
from trialwatch.db import costs as costs_db
from trialwatch.db import jobs as jobs_db
from trialwatch.jobs import PRIORITY_AUTOMATIC
from trialwatch.jobs import currency, steps
from trialwatch.jobs.retry import PermanentError
from trialwatch.jobs.steps import Context, Outcome
from trialwatch.search import annotate
from trialwatch.sources import registry
from trialwatch.trials import ocr, pages, readiness

# Which trials of a source it transfers (core.TRANSFER_CHOICES): every one it lists
TRANSFER_WHICH = ("listed",)

Step = Callable[[Context, psycopg.Connection, dict], Outcome]


def _sources(conn: psycopg.Connection, capability: str) -> list[core.RegisteredSource]:
    """The switched-on sources whose adapter can do this ("lists" or "transfers")."""
    found = []
    for source in core.registered_sources(conn):
        if not source.enabled or not source.adapter:
            continue
        adapter_class = registry.adapter_class(source.adapter)
        if getattr(adapter_class, capability):
            found.append(source)
    return found


def _transfer(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    source = params["source"]
    # recruiting trials first (patient search, ADR-008)
    keys = core.keys_to_transfer_any(conn, source, TRANSFER_WHICH)
    ctx.add(f"{len(keys)} trials of {source} are {' or '.join(TRANSFER_WHICH)}")
    return steps.run_transfer(ctx, conn, {"source": source, "keys": keys})


def _ocr(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    """OCR for every file OCR has not looked at, of the kinds the check reads, before the check reads
    them: however long it takes. Free: no model is called."""
    if not ocr.ocr_available():
        ctx.add("tesseract is not installed here: no OCR")
        return Outcome({"files": 0, "skipped": "tesseract not installed"})
    settings = check_settings.load(params["config"])
    kinds = requirement_sets.load(settings.requirements).document_kinds
    found = pages.ocr_missing(conn, None, kinds, progress=ctx.add, should_stop=ctx.should_stop)
    ctx.add(f"{found.files} files looked at: {found.image_pages} picture pages, {found.read_pages} read by OCR; "
            f"{found.garbled_pages} garbled pages read again; {found.image_area_pages} pages' images read; "
            f"page text changed in {len(found.trial_ids)} trials")
    # a file whose OCR failed is shown, never a reason to try the refresh again: the next refresh tries
    # again what may pass (core.file.ocr_error), and a trial does not wait for it
    return Outcome({"files": found.files, "picture_pages": found.image_pages, "read_pages": found.read_pages,
                    "garbled_pages": found.garbled_pages, "image_area_pages": found.image_area_pages,
                    "trials_changed": len(found.trial_ids), "left": found.left}, {},
                   {**found.failed, **found.lasting})


def _annotate(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    """Tag the recruiting trials not tagged for their current profile: here, or, with calls in batches,
    as a job of its own."""
    settings = annotate.load_settings()
    params = {**params, "every": True, "all": True, "reuse": True}
    if settings.mode != "batch" or ctx.foreground:
        return steps.run_annotate(ctx, conn, params)
    chosen = steps.trials_to_tag(conn, ctx, params, settings)
    ctx.add(f"{len(chosen)} recruiting trials to tag with {settings.model} (effort {settings.effort}), "
            "each from its recorded answer where nothing it is asked changed")
    return queue_step(ctx, conn, "annotate", {"trial_ids": chosen, "reuse": True, "since": params["since"]},
                      len(chosen))


def _check(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    """Check every trial ready for a check, with today's code and texts; the trials not ready are named
    in the currency report. Here, or, with calls in batches, as a job of its own."""
    config_name = params["config"]
    settings = check_settings.load(config_name)
    requirement_set = requirement_sets.load(settings.requirements)
    ready = readiness.ready_trials(conn, requirement_set.document_kinds)
    ctx.add(f"{len(ready)} trials ready for a check: each checked with today's code, prompt and requirement "
            "set; what the model was already asked is answered from its record")
    check_params = {"trial_ids": ready, "config": config_name, "reuse": True, "since": params["since"]}
    if settings.mode == "batch" and not ctx.foreground:
        return queue_step(ctx, conn, "check", check_params, len(ready))
    outcome = steps.run_check(ctx, conn, check_params)
    outcome.result["ready"] = len(ready)
    return outcome


def _check_items(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    """The 24 items of Annex IV: the check step with its own setup. The first time it asks about every
    trial, which is worth a limit: without a monthly one, it asks nothing."""
    if costs_db.monthly_cap(conn) is None:
        ctx.add("no monthly spending limit is set (/admin/spend): the 24 items are not asked for")
        return Outcome({"trials": 0, "skipped": "no monthly spending limit"})
    return _check(ctx, conn, {**params, "config": check_settings.ITEMS})


def queue_step(ctx: Context, conn: psycopg.Connection, kind: str, params: dict, count: int) -> Outcome:
    """A paid step whose calls go in batches, queued as a job of its own (automatic, held by the cap
    like the refresh): it waits on its batches without keeping the worker. None is queued while one of
    that kind and setup is still open: what it does not cover waits for the next refresh."""
    if count == 0:
        return Outcome({"trials": 0})
    open_job = jobs_db.open_automatic_job(conn, kind, params.get("config"))
    if open_job is not None:
        # this refresh's own, queued by an earlier attempt: it goes on, nothing is queued twice
        if jobs_db.job(conn, open_job).params.get("since") == params.get("since"):
            ctx.add(f"job {open_job} ({kind}), queued by an earlier attempt of this refresh, is still open")
            return Outcome({"trials": count, "queued_job": open_job})
        # an earlier refresh's, never expected (a batch ends within 24 hours): said loudly, and the refresh
        # is tried again later
        return Outcome({"trials": count, "open_job": open_job},
                       broken=f"job {open_job} ({kind}) from an earlier refresh is still open")
    # it names the refresh: while the refresh runs, the job leaves the currency report to it (jobs/currency.py)
    params = {**params, "refresh": ctx.job.id}
    job_id = jobs_db.enqueue(conn, kind, params, max_attempts=ctx.job.max_attempts, automatic=True,
                             priority=PRIORITY_AUTOMATIC)
    ctx.add(f"job {job_id} queued: {kind} of {count} trials, its model calls in batches")
    return Outcome({"trials": count, "queued_job": job_id})


def _run(ctx: Context, conn: psycopg.Connection, name: str, step: Step, params: dict, result: dict,
         failed: dict[str, str], left: dict[str, str] | None = None) -> bool:
    """Run one step, as the refresh (its runs name the refresh's job, its retries are the refresh's).
    What failed in it is one of the refresh's failures, not the end of the refresh; what it left to
    people is the refresh's too (`left`). Its result goes in the refresh's under `name`; True when
    nothing in it failed."""
    ctx.add(f"— {name}")
    try:
        outcome = step(ctx, conn, params)
    except PermanentError as exc:
        error = str(exc)
    except Exception as exc:  # a network error, a busy source: tried again with the refresh
        error = f"{type(exc).__name__}: {exc}"
        ctx.add(traceback.format_exc())
    else:
        result[name] = outcome.result
        for item, item_error in outcome.failed.items():
            failed[f"{name}, {item}"] = item_error
        if left is not None:
            for item, item_error in outcome.left.items():
                left[f"{name}, {item}"] = item_error
        if outcome.broken is not None:
            ctx.add(f"{name} failed: {outcome.broken}")
            failed[name] = outcome.broken
        return not outcome.failed and outcome.broken is None
    ctx.add(f"{name} failed: {error}")
    # the step as a whole, by its bare name (its items are "<step>, <item>"): the refresh fails
    failed[name] = error
    return False


def _ended(result: dict, failed: dict[str, str], left: dict[str, str]) -> Outcome:
    """The refresh's outcome: a step that failed as a whole (it raised: a crash, a database or network
    error; or the source's list could not be read) fails the refresh; items that failed or were left in
    steps that ran make it partial (jobs/worker.py)."""
    broken = []
    for name, error in failed.items():
        if ", " not in name:
            broken.append(f"{name}: {error}")
    whole = None
    if broken:
        whole = "; ".join(broken)
    return Outcome(result, failed, left, broken=whole)


def run_refresh(ctx: Context, conn: psycopg.Connection, params: dict) -> Outcome:
    result = {}
    failed: dict[str, str] = {}
    left: dict[str, str] = {}
    # the sources an earlier attempt of this refresh synced without a failure
    earlier = {}
    if ctx.job is not None:
        earlier = ctx.job.result
    synced = list(earlier.get("synced", []))
    result["synced"] = synced
    # when this refresh began: what a trial got from then on is current (jobs/currency.py)
    since = _began(ctx)
    result["since"] = since
    for source in _sources(conn, "lists"):
        if ctx.should_stop():
            return _ended(result, failed, left)
        name = f"sync {source.code}"
        if source.code in synced:
            ctx.add(f"— {name}: synced in an earlier attempt")
            continue
        if _run(ctx, conn, name, steps.run_sync, {"source": source.code}, result, failed):
            synced.append(source.code)
    for source in _sources(conn, "transfers"):
        if ctx.should_stop():
            return _ended(result, failed, left)
        _run(ctx, conn, f"transfer {source.code}", _transfer, {"source": source.code}, result, failed, left)
    # OCR before the checks, so they read what it finds (free: no model is called)
    if ctx.should_stop():
        return _ended(result, failed, left)
    config_name = params.get("config", check_settings.DEFAULT)
    _run(ctx, conn, "ocr", _ocr, {"config": config_name}, result, failed, left)
    # the steps that call a paid model: an automatic refresh is held by the spending cap from here on
    ctx.watch_cap = ctx.automatic
    if ctx.should_stop():
        return _ended(result, failed, left)
    _run(ctx, conn, "annotate", _annotate, {"since": since}, result, failed, left)
    if ctx.should_stop():
        return _ended(result, failed, left)
    _run(ctx, conn, "check", _check, {"config": config_name, "since": since}, result, failed, left)
    if ctx.should_stop():
        return _ended(result, failed, left)
    _run(ctx, conn, "items", _check_items, {"since": since}, result, failed, left)
    # with no tagging or check job of it left open (all ran here, or they ended already), the report is here
    currency.write_if_last(ctx, conn, {"since": since, "config": config_name}, result)
    return _ended(result, failed, left)


def _began(ctx: Context) -> str:
    """When this refresh began (its first attempt), as ISO text: kept in its result for later attempts."""
    if ctx.job is not None and ctx.job.result and ctx.job.result.get("since"):
        return ctx.job.result["since"]
    if ctx.job is not None and ctx.job.created_at is not None:
        return ctx.job.created_at.isoformat()
    return datetime.now(UTC).isoformat()

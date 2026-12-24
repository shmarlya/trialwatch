"""The currency report: after a refresh (ADR-010), which trials are not current with their source, their
documents and today's code, and why, step by step. A trial is current when, since the refresh began:

- transfer: the source lists it and its evidence was transferred completely (a trial the source no longer
  lists is kept as it was, and counted apart);
- ocr: OCR has looked at its files of the kinds the check reads for everything it looks for now
  (trials/ocr.LOOKS_FOR: pictures, garbled text layers, images on text pages) and none failed; files over
  config.ocr_max_pages() pages are never looked at, by design;
- check: it has a judgement made or confirmed by a run that started since, not outdated; a trial whose
  evidence is not ready says why (trials/readiness.py);
- items: the same for the 24 items of Annex IV, when the refresh asks for them (a monthly limit is set);
- tags: a recruiting trial has tags for its current profile.

The refresh's last job to end writes it (its result's `currency`, and its lines): the refresh itself when
it runs its checks here, else the last of the check and tagging jobs it queued.
"""

from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from trialwatch import config
from trialwatch.checks import requirements as requirement_sets
from trialwatch.checks import settings as check_settings
from trialwatch.db import core
from trialwatch.db import costs as costs_db
from trialwatch.db import currency as currency_db
from trialwatch.trials import ocr, readiness

STEPS = ("transfer", "ocr", "check", "items", "tags")
# How many trials of each step the report names (the counts by reason are always whole)
EXAMPLES = 50


@dataclass
class Report:
    since: datetime
    # every trial a source lists, and those it no longer lists (kept, not refreshed)
    listed: int = 0
    not_listed: int = 0
    # step -> trial id -> why it is not current
    problems: dict[str, dict[int, str]] = field(default_factory=dict)
    # tesseract is not installed where the report was made: OCR could not be checked
    ocr_unavailable: bool = False
    # no monthly spending limit is set: the refresh did not ask for the 24 items (jobs/refresh.py)
    items_not_asked: bool = False

    def not_current(self) -> set[int]:
        found = set()
        for trials in self.problems.values():
            found.update(trials)
        return found

    def by_reason(self, step: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        for why in self.problems.get(step, {}).values():
            # the reason without its details (an error's text), so like ones count together
            reason = why.split(":", 1)[0]
            counts[reason] = counts.get(reason, 0) + 1
        return dict(sorted(counts.items(), key=lambda item: -item[1]))


def report(conn: psycopg.Connection, since: datetime, config_name: str = check_settings.DEFAULT) -> Report:
    settings = check_settings.load(config_name)
    requirement_set = requirement_sets.load(settings.requirements)
    kinds = requirement_set.document_kinds
    found = Report(since)
    found.not_listed = currency_db.not_listed(conn)
    transfer = {}
    for trial_id, _key, why in currency_db.not_transferred(conn, since):
        transfer[trial_id] = why
    found.problems["transfer"] = transfer
    if ocr.ocr_available():
        found.problems["ocr"] = dict(currency_db.ocr_missing(conn, kinds, config.ocr_max_pages(), ocr.LOOKS_FOR))
    else:
        found.ocr_unavailable = True
    found.problems["check"] = _not_checked(conn, requirement_set, since)
    if costs_db.monthly_cap(conn) is None:
        found.items_not_asked = True
    else:
        items = requirement_sets.load(check_settings.load(check_settings.ITEMS).requirements)
        found.problems["items"] = _not_checked(conn, items, since)
    tags = {}
    for trial_id in currency_db.untagged(conn):
        tags[trial_id] = "no tags for its current profile"
    found.problems["tags"] = tags
    found.listed = currency_db.listed(conn)
    return found


def _not_checked(
    conn: psycopg.Connection, requirement_set: requirement_sets.RequirementSet, since: datetime
) -> dict[int, str]:
    """The trials with no current judgement against this set, and why."""
    checkable = core.trials_with_pages(conn, requirement_set.document_kinds)
    found = currency_db.check_state(conn, checkable, requirement_set.name, since)
    for trial_id, why in readiness.not_ready(conn, checkable, requirement_set.document_kinds).items():
        found[trial_id] = f"not ready: {why}"
    return found


def lines(found: Report, names: dict[int, str]) -> list[str]:
    """The report in words: one line per step, then the trials not current, EXAMPLES a step at most."""
    out = [
        f"currency since {found.since.isoformat(timespec='minutes')}: {found.listed} trials listed, "
        f"{len(found.not_current())} not current; {found.not_listed} no longer listed (kept, not refreshed)"
    ]
    for step in STEPS:
        trials = found.problems.get(step, {})
        if step == "ocr" and found.ocr_unavailable:
            out.append("  ocr: not checked (tesseract is not installed here)")
            continue
        if step == "items" and found.items_not_asked:
            out.append("  items: not asked (no monthly spending limit is set)")
            continue
        if not trials:
            out.append(f"  {step}: every trial current")
            continue
        reasons = ", ".join(f"{reason} {count}" for reason, count in found.by_reason(step).items())
        out.append(f"  {step}: {len(trials)} not current ({reasons})")
        for trial_id in sorted(trials)[:EXAMPLES]:
            out.append(f"    {names.get(trial_id, trial_id)}: {trials[trial_id]}")
    return out


def as_result(found: Report, names: dict[int, str]) -> dict:
    """The report for a job's result: counts by step and reason, and the trials named, EXAMPLES a step."""
    result: dict = {
        "since": found.since.isoformat(),
        "listed": found.listed,
        "not_listed": found.not_listed,
        "not_current": len(found.not_current()),
        "ocr_checked": not found.ocr_unavailable,
        "items_asked": not found.items_not_asked,
    }
    for step in STEPS:
        trials = found.problems.get(step, {})
        named = {}
        for trial_id in sorted(trials)[:EXAMPLES]:
            named[str(names.get(trial_id, trial_id))] = trials[trial_id]
        result[step] = {"not_current": len(trials), "by_reason": found.by_reason(step), "trials": named}
    return result


def write_if_last(ctx, conn: psycopg.Connection, params: dict, result: dict) -> None:
    """Add the currency report to `result` and the job's lines when this job is the refresh's last one
    to end (params `since`: when the refresh began); else nothing, the last one writes it. The refresh
    itself counts while it runs (its jobs name it): a job ending before it leaves the report to it. The
    worker calls this as a refresh's check or tagging job ends, whichever way (jobs/worker.py), and the
    refresh after its last step. Jobs ending at once decide one after the other (an advisory lock on
    `since`): each marks itself as ending first, so the later one sees the earlier as done and writes it."""
    since = params.get("since")
    if not since:
        return
    job_id = None
    if ctx.job is not None:
        job_id = ctx.job.id
    with conn.transaction():
        currency_db.lock_refresh(conn, since)
        if job_id is not None:
            currency_db.mark_ending(conn, job_id)
        still_open = currency_db.open_refresh_jobs(conn, since, job_id)
    if still_open:
        ctx.add("the currency report is written by the refresh's last job to end")
        return
    config_name = params.get("config", check_settings.DEFAULT)
    if config_name == check_settings.ITEMS:
        # the job for the 24 items ended last: the report is about the whole refresh all the same
        config_name = check_settings.DEFAULT
    found = report(conn, datetime.fromisoformat(since), config_name)
    names = core.trial_names(conn, sorted(found.not_current()))
    for line in lines(found, names):
        ctx.add(line)
    result["currency"] = as_result(found, names)

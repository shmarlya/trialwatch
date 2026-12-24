"""Jobs (src/trialwatch/jobs/): the queue in the database, the worker's attempts and retries, the
refresh that syncs, transfers and checks what changed, and the spending cap that holds automatic
checks. Against a fake CTIS and a fake model."""

import contextlib
import copy
import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import psycopg
import pytest
from test_cli import Calls
from test_evidence import CT, CT_2, GOOD, PAGES, FakeClient, PageTexts, payload, seed
from test_sources_ctis import FakeCtis, listed_row
from typer.testing import CliRunner

from trialwatch import cli, db
from trialwatch.db import SESSION_OPTIONS, core
from trialwatch.db import checks as checks_db
from trialwatch.db import costs as costs_db
from trialwatch.db import jobs as jobs_db
from trialwatch.jobs import refresh, retry, steps, tasks, worker
from trialwatch.sources import ctis


def queue(conn, kind, params, actor="test-person", **options):
    core.act_as(conn, actor)
    if "max_attempts" not in options:
        options["max_attempts"] = tasks.TASKS[kind].max_attempts
    # the prepared options are passed as keyword arguments to the library call
    return jobs_db.enqueue(conn, kind, params, **options)


def work(app_conn, monkeypatch):
    """Run the worker until nothing is due, a job waiting on a batch going on as soon as its batch has
    ended (the fake model answers at once); returns the jobs it ran."""
    ran = worker.run(once=True)
    while answer_batches(app_conn):
        ran += worker.run(once=True)
    return ran


def answer_batches(conn):
    """Ask now about the batches waiting jobs wait on; returns the jobs queued again."""
    conn.execute("UPDATE jobs.job SET wait_until = now() WHERE status = 'waiting'")
    return worker.wake_answered(conn)


def due_now(conn, job_id):
    conn.execute("UPDATE jobs.job SET run_after = now() WHERE id = %s", (job_id,))


def line_texts(conn, job_id):
    texts = []
    for line in jobs_db.lines(conn, job_id):
        texts.append(line.line)
    return texts


class ManyCtis(FakeCtis):
    """A CTIS that has a record for each listed trial (not one record for all)."""

    def __init__(self, records, listing):
        super().__init__(records[CT], listing)
        self.records = records

    def retrieve(self, ct_number):
        if self.retrieve_error is not None:
            raise self.retrieve_error
        return copy.deepcopy(self.records[ct_number])


class Model:
    """The fake model the worker's checks call: GOOD answers, as many as asked."""

    def __init__(self):
        self.client = FakeClient()
        self.client.replies = _endless_good()

    def __call__(self):
        return self.client


class _endless_good(list):
    def pop(self, index=-1):
        return GOOD


@pytest.fixture
def fake_world(app_conn, monkeypatch):
    """CTIS lists CT and CT_2, each with a results summary whose pages read as PAGES; the model answers GOOD."""
    fake = ManyCtis({CT: payload(CT), CT_2: payload(CT_2)}, [listed_row(CT), listed_row(CT_2)])

    @contextlib.contextmanager
    def open_fake(name):
        yield ctis.CtisAdapter(fake)

    monkeypatch.setattr(steps.registry, "open_adapter", open_fake)
    monkeypatch.setattr("trialwatch.trials.pages.extract_pages", PageTexts(PAGES))
    model = Model()
    monkeypatch.setattr(steps, "anthropic_client", model)
    # the weekly schedule is not due in these tests
    core.act_as(app_conn, "test-person")
    app_conn.execute("UPDATE jobs.schedule SET enabled = false")
    return fake, model


# --- the queue -----------------------------------------------------------------------------------

def test_a_job_is_claimed_once_and_its_attempt_counted(conn):
    first = queue(conn, "sync", {"source": "ctis"})
    second = queue(conn, "sync", {"source": "ctis"}, priority=10)
    claimed = jobs_db.claim_next(conn, "w1")
    # lower priority first
    assert (claimed.id, claimed.status, claimed.attempts, claimed.locked_by) == (second, "running", 1, "w1")
    assert jobs_db.claim_next(conn, "w2").id == first
    assert jobs_db.claim_next(conn, "w3") is None


def test_every_kind_the_database_allows_has_a_task(conn):
    definition = conn.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                              "WHERE conname = 'job_kind_check'").fetchone()[0]
    for kind in tasks.TASKS:
        assert f"'{kind}'" in definition
    assert definition.count("'::text") == len(tasks.TASKS)


def test_the_registry_checks_params_before_a_job_is_queued():
    assert tasks.problem("index", {}) == "unknown kind of job 'index'"
    assert tasks.problem("transfer", {"source": "ctis"}) == "choose trials, or which of the source's trials to transfer"
    assert tasks.problem("check", {"config": "default"}) == "choose trials, or every trial ready for a check"
    assert tasks.problem("refresh", {}) is None
    assert "no-such-setup" in tasks.problem("refresh", {"config": "no-such-setup"})


def test_the_progress_lines_of_jobs_ended_long_ago_are_forgotten(conn):
    old = queue(conn, "sync", {"source": "ctis"})
    recent = queue(conn, "sync", {"source": "ctis"})
    for job_id in (old, recent):
        jobs_db.add_line(conn, job_id, 1, "a line")
        jobs_db.finish(conn, job_id, "succeeded", {})
    conn.execute("UPDATE jobs.job SET finished_at = now() - interval '91 days' WHERE id = %s", (old,))
    worker.purge(conn)
    assert (len(jobs_db.lines(conn, old)), len(jobs_db.lines(conn, recent))) == (0, 1)
    # the job itself stays
    assert jobs_db.job(conn, old).status == "succeeded"


def test_two_workers_never_take_the_same_job(database_url):
    one = psycopg.connect(database_url, autocommit=True, options=SESSION_OPTIONS)
    two = psycopg.connect(database_url, autocommit=True, options=SESSION_OPTIONS)
    created = []
    try:
        core.act_as(one, "test-person")
        core.act_as(two, "test-person")
        for _ in range(2):
            created.append(jobs_db.enqueue(one, "sync", {"source": "nowhere"}, max_attempts=1, priority=1))
        taken = [jobs_db.claim_next(one, "w1").id, jobs_db.claim_next(two, "w2").id]
        assert sorted(taken) == sorted(created)
    finally:
        one.execute("DELETE FROM jobs.job_line WHERE job_id = ANY(%s)", (created,))
        one.execute("DELETE FROM jobs.job WHERE id = ANY(%s)", (created,))
        one.close()
        two.close()


def test_a_failed_attempt_is_tried_later_then_left_failed(app_conn, monkeypatch):
    job_id = queue(app_conn, "sync", {"source": "ctis"}, max_attempts=2)

    def failing(ctx, conn, params):
        raise httpx.ConnectError("CTIS is down")

    monkeypatch.setitem(tasks.TASKS, "sync", dataclasses.replace(tasks.TASKS["sync"], run=failing))
    assert work(app_conn, monkeypatch) == 1
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts, job.last_error) == ("queued", 1, "ConnectError: CTIS is down")
    # it waits about a minute before the next attempt
    waits = app_conn.execute("SELECT run_after - now() FROM jobs.job WHERE id = %s", (job_id,)).fetchone()[0]
    assert timedelta(seconds=50) < waits < timedelta(seconds=70)
    due_now(app_conn, job_id)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts) == ("failed", 2)
    assert job.finished_at is not None and jobs_db.needing_attention(app_conn) == 1
    assert "— attempt" not in "".join(line_texts(app_conn, job_id))
    assert "attempt 2 of 2" in line_texts(app_conn, job_id)[-3]
    # an admin tries it once more
    assert jobs_db.retry_now(app_conn, job_id)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.max_attempts, job.finished_at) == ("queued", 3, None)


def test_every_kind_is_tried_twice():
    for task in tasks.TASKS.values():
        assert task.max_attempts == 2


def test_items_that_still_fail_on_the_last_attempt_make_the_job_partial(app_conn, monkeypatch):
    job_id = queue(app_conn, "sync", {"source": "ctis"}, max_attempts=2)

    def one_trial_fails(ctx, conn, params):
        return steps.Outcome({"listed": 10}, {"2024-000001-01-00": "ConnectError: CTIS is down"})

    monkeypatch.setitem(tasks.TASKS, "sync", dataclasses.replace(tasks.TASKS["sync"], run=one_trial_fails))
    work(app_conn, monkeypatch)
    assert (jobs_db.job(app_conn, job_id).status, jobs_db.job(app_conn, job_id).attempts) == ("queued", 1)
    due_now(app_conn, job_id)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts) == ("partial", 2)
    assert job.finished_at is not None and job.last_error.startswith("1 failed: 2024-000001-01-00")
    # listed under Ended, not in the staff banner: what it left may be for good
    assert jobs_db.needing_attention(app_conn) == 0
    # an admin tries it once more
    assert jobs_db.retry_now(app_conn, job_id)


def test_a_step_that_failed_as_a_whole_fails_the_job(app_conn, monkeypatch):
    job_id = queue(app_conn, "sync", {"source": "ctis"}, max_attempts=1)

    def list_unread(ctx, conn, params):
        return steps.Outcome({"listed": 0}, {"list": "ReadTimeout: no answer"}, broken="ReadTimeout: no answer")

    monkeypatch.setitem(tasks.TASKS, "sync", dataclasses.replace(tasks.TASKS["sync"], run=list_unread))
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.last_error) == ("failed", "ReadTimeout: no answer")


def test_a_refresh_step_that_crashes_fails_the_refresh(app_conn, fake_world, monkeypatch):
    def crashing(ctx, conn, params):
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(refresh, "_ocr", crashing)
    job_id = refresh_job(app_conn, max_attempts=1)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "failed", line_texts(app_conn, job_id)
    assert job.last_error == "ocr: OperationalError: server closed the connection unexpectedly"
    # the steps after it still ran
    assert "check" in job.result


def test_a_permanent_error_fails_at_once(app_conn, monkeypatch):
    unknown = queue(app_conn, "sync", {"source": "nowhere"})
    bad_setup = queue(app_conn, "check", {"every": True, "config": "../default"})
    work(app_conn, monkeypatch)
    assert (jobs_db.job(app_conn, unknown).status, jobs_db.job(app_conn, unknown).attempts) == ("failed", 1)
    assert jobs_db.job(app_conn, unknown).last_error == "no source 'nowhere' is registered"
    assert jobs_db.job(app_conn, bad_setup).status == "failed"
    assert "no setup '../default'" in jobs_db.job(app_conn, bad_setup).last_error


def test_the_backoff_grows_and_only_passing_errors_are_retried():
    assert timedelta(minutes=1) <= retry.backoff(1) <= timedelta(minutes=1.1)
    assert timedelta(minutes=5) <= retry.backoff(2) <= timedelta(minutes=5.5)
    assert timedelta(hours=6) <= retry.backoff(9) <= timedelta(hours=6.6)
    assert retry.is_transient("InternalServerError: overloaded")
    assert retry.is_transient("widening: APIConnectionError: Connection error.")
    assert not retry.is_transient("no readable page text in its documents (scanned PDF?)")
    assert not retry.is_transient("stop_reason refusal (cyber)")
    assert not retry.is_transient(None)


def test_a_job_whose_worker_died_goes_back_to_the_queue(conn):
    job_id = queue(conn, "sync", {"source": "ctis"})
    jobs_db.claim_next(conn, "dead-worker")
    assert jobs_db.requeue_stalled(conn, timedelta(minutes=5)) == []
    conn.execute("UPDATE jobs.job SET heartbeat_at = now() - interval '10 minutes' WHERE id = %s", (job_id,))
    assert jobs_db.requeue_stalled(conn, timedelta(minutes=5)) == [job_id]
    job = jobs_db.job(conn, job_id)
    assert (job.status, job.attempts, job.locked_by) == ("queued", 1, None)
    assert "stopped" in job.last_error


def test_cancelling_a_queued_job_ends_it_and_a_running_one_after_its_item(conn):
    waiting = queue(conn, "sync", {"source": "ctis"})
    assert jobs_db.request_cancel(conn, waiting) == "cancelled"
    assert jobs_db.job(conn, waiting).status == "cancelled"
    assert jobs_db.request_cancel(conn, waiting) is None
    running = queue(conn, "sync", {"source": "ctis"})
    jobs_db.claim_next(conn, "w")
    assert jobs_db.request_cancel(conn, running) == "running"
    job = jobs_db.job(conn, running)
    ctx = steps.JobContext(conn, job)
    assert ctx.should_stop() and ctx.cancelled


# --- the steps ----------------------------------------------------------------------------------

def test_a_check_job_judges_its_trials_as_its_creator_and_records_the_job(app_conn, fake_world, monkeypatch):
    trial = seed(app_conn)
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"}, actor="ada@test.example")
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    run_id = job.result["check_run"]
    assert jobs_db.runs_of(app_conn, job_id).check_runs == [run_id]
    # its calls in a batch, at half price (ADR-009)
    calls = app_conn.execute("SELECT job_id, cost_usd, tier FROM core.llm_call WHERE check_run_id = %s",
                             (run_id,)).fetchall()
    assert calls == [(job_id, Decimal("0.000038"), "batch")]
    assert jobs_db.job_cost(app_conn, job_id) == Decimal("0.000038")
    assert job.result["cost"] == "$0.0000"
    # it waited on its batch without counting an attempt
    assert job.attempts == 1
    assert any(line.startswith("waiting: Anthropic answers 1 requests") for line in line_texts(app_conn, job_id))


def test_a_check_job_asked_for_now_calls_the_model_directly(app_conn, fake_world, monkeypatch):
    trial = seed(app_conn)
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default", "mode": "direct"})
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    calls = app_conn.execute("SELECT cost_usd, tier FROM core.llm_call WHERE check_run_id = %s",
                             (job.result["check_run"],)).fetchall()
    assert calls == [(Decimal("0.000075"), "direct")]
    assert tasks.problem("check", {"trial_ids": [trial], "mode": "later"}) == "mode must be one of batch, direct"


def test_a_check_retry_judges_only_trials_whose_call_failed_for_a_passing_reason(app_conn, fake_world, monkeypatch):
    first = seed(app_conn)
    second = seed(app_conn, ct_number=CT_2)
    fake, model = fake_world
    overloaded = httpx.Response(529, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    import anthropic

    replies = [GOOD, anthropic.InternalServerError("overloaded", response=overloaded, body=None)]
    model.client.replies = replies
    job_id = queue(app_conn, "check", {"trial_ids": [first, second], "config": "default", "mode": "direct"})
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts) == ("queued", 1)
    assert "InternalServerError" in job.last_error
    model.client.replies = _endless_good()
    model.client.requests = []
    due_now(app_conn, job_id)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    # only the trial whose call failed was asked again
    assert len(model.client.requests) == 1
    assert len(jobs_db.runs_of(app_conn, job_id).check_runs) == 2


def test_a_transfer_retry_takes_only_the_keys_not_transferred_yet(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    job_id = queue(app_conn, "transfer", {"source": "ctis", "keys": [CT, CT_2]})
    job = jobs_db.claim_next(app_conn, "w")
    app_conn.execute("UPDATE jobs.job SET attempts = 2 WHERE id = %s", (job_id,))
    worker.run_one(app_conn, jobs_db.job(app_conn, job_id), "w")
    assert jobs_db.job(app_conn, job_id).status == "succeeded"
    retried = jobs_db.job(app_conn, job_id)
    assert steps.transfer_keys(app_conn, steps.JobContext(app_conn, retried), retried.params) == []
    assert job.attempts == 1


def test_a_transfer_retry_by_kind_redoes_the_trials_its_first_attempt_chose(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    sync = queue(app_conn, "sync", {"source": "ctis"})
    work(app_conn, monkeypatch)
    assert jobs_db.job(app_conn, sync).status == "succeeded"
    fake.retrieve_error = RuntimeError("CTIS is down")
    job_id = queue(app_conn, "transfer", {"source": "ctis", "which": "pending", "limit": 1})
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "queued" and job.result["chosen"] == [CT]
    # the next attempt takes the trial that failed, not the next pending one
    fake.retrieve_error = None
    due_now(app_conn, job_id)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    assert "1 trials to transfer from ctis (pending" in "\n".join(line_texts(app_conn, job_id))
    assert core.keys_to_transfer(app_conn, "ctis", "pending") == [CT_2]


def job_count(conn):
    return sum(jobs_db.status_counts(conn).values())


def test_the_commands_run_the_same_steps_here_and_now(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    monkeypatch.setattr(cli, "load_env_file", Calls())
    runner = CliRunner()
    jobs_before = job_count(app_conn)
    # the params are checked as a job's are
    refused = runner.invoke(cli.app, ["source", "transfer", "ctis", CT, "--which", "pending"])
    assert refused.exit_code == 2 and "not both" in refused.output
    synced = runner.invoke(cli.app, ["source", "sync", "ctis"])
    assert synced.exit_code == 0, synced.output
    transferred = runner.invoke(cli.app, ["source", "transfer", "ctis", "--which", "pending", "--limit", "1"])
    assert transferred.exit_code == 0, transferred.output
    assert "1 trials to transfer from ctis (pending)" in transferred.output
    dry_run = runner.invoke(cli.app, ["check", "evidence", "--all", "--dry-run"])
    assert dry_run.exit_code == 0, dry_run.output
    assert "dry run: nothing was sent" in dry_run.output and checked_trials(model) == 0
    checked = runner.invoke(cli.app, ["check", "evidence", "--all"])
    assert checked.exit_code == 0, checked.output
    assert "1 trials · " in checked.output and checked_trials(model) == 1
    # nothing was queued: the command line runs the steps itself
    assert job_count(app_conn) == jobs_before


# --- the refresh ---------------------------------------------------------------------------------

def refresh_job(conn, **options):
    return queue(conn, "refresh", {}, actor=db.SYSTEM_ACTOR, automatic=True, **options)


def checked_trials(model):
    return len(model.client.requests)


def test_the_refresh_takes_every_trial_and_pays_only_for_what_changed(app_conn, fake_world, monkeypatch,
                                                                       admin_client):
    """Every listed trial is transferred and checked at every refresh (ADR-010); a request asked before is
    answered from its record, so an unchanged trial costs nothing and its judgement is confirmed."""
    fake, model = fake_world
    job_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", (job.last_error, line_texts(app_conn, job_id))
    assert job.result["synced"] == ["ctis"]
    assert job.result["transfer ctis"]["trials"] == 2
    assert job.result["check"]["trials"] == 2
    assert checked_trials(model) == 2
    # its check is a job of its own, its calls in batches: the refresh's runs name the refresh, the check
    # run names that job, and both are TrialWatch's own
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    assert check_job.status == "succeeded" and check_job.automatic
    runs = jobs_db.runs_of(app_conn, job_id)
    assert len(runs.check_runs) == 0 and len(runs.ingest_runs) == 2
    assert len(jobs_db.runs_of(app_conn, check_job.id).check_runs) == 1
    actors = app_conn.execute("SELECT DISTINCT a.name FROM checks.run r JOIN core.actor a ON a.id = r.actor_id "
                              "WHERE r.job_id = %s", (check_job.id,)).fetchall()
    assert actors == [(db.SYSTEM_ACTOR,)]
    # the last job of the refresh says every trial is current
    assert check_job.result["currency"]["not_current"] == 0, check_job.result["currency"]
    judgements = app_conn.execute("SELECT count(*) FROM checks.judgement").fetchone()[0]

    # a week later nothing changed: both trials are transferred and checked again, nothing is asked anew,
    # and their judgements are confirmed, not saved twice
    second = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, second)
    assert job.status == "succeeded", job.last_error
    assert job.result["transfer ctis"]["trials"] == 2 and job.result["check"]["trials"] == 2
    assert checked_trials(model) == 2
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    assert check_job.result["confirmed"] == 2 and check_job.result["currency"]["not_current"] == 0
    assert app_conn.execute("SELECT count(*) FROM checks.judgement").fetchone()[0] == judgements
    [confirming_run] = jobs_db.runs_of(app_conn, check_job.id).check_runs
    assert len(checks_db.confirmed_trials(app_conn, confirming_run)) == 2
    # its page names them, each with the run whose judgement it confirmed
    page = admin_client.get(f"/runs/{confirming_run}").text
    assert "Confirmed unchanged" in page and CT in page and CT_2 in page

    # CTIS changed the results summary (the day before; in this world both trials link the same document):
    # its new version's page text is the same, so each request is too and its answer is reused; both trials
    # still get a new judgement, since they read another document version. (A trial changed on the
    # refresh's own day stays stale until the next one: the list gives the day of a change, not its time.)
    fake.records[CT]["documents"][0]["systemVersion"] = "2"
    yesterday = datetime.now(UTC) - timedelta(days=1)
    app_conn.execute("UPDATE core.evidence_transfer SET transferred_at = transferred_at - interval '2 days'")
    fake.listing = [listed_row(CT, updated=yesterday.strftime("%d/%m/%Y")), listed_row(CT_2)]
    third = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, third)
    assert job.status == "succeeded", job.last_error
    assert job.result["transfer ctis"]["trials"] == 2 and job.result["check"]["trials"] == 2
    assert checked_trials(model) == 2
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    assert check_job.result["confirmed"] == 0 and check_job.result["labels"] == {"not full": 2}
    assert app_conn.execute("SELECT count(*) FROM checks.judgement").fetchone()[0] == judgements + 2
    assert check_job.result["currency"]["not_current"] == 0


def test_the_refresh_asks_again_only_what_another_prompt_changes(app_conn, fake_world, monkeypatch):
    """Another prompt changes every request, so every trial is asked again; the same prompt asks nothing."""
    from trialwatch.checks import prompts

    fake, model = fake_world
    refresh_job(app_conn)
    work(app_conn, monkeypatch)
    assert checked_trials(model) == 2
    refresh_job(app_conn)
    work(app_conn, monkeypatch)
    assert checked_trials(model) == 2
    prompt = prompts.load_prompt("evidence")
    other = dataclasses.replace(prompt, text=prompt.text + "\nBe brief.", sha256=b"\x00" * 32)
    monkeypatch.setattr(steps, "load_prompt", lambda name: other)
    monkeypatch.setattr("trialwatch.checks.evidence.load_prompt", lambda name: other)
    job_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    assert jobs_db.job(app_conn, job_id).result["check"]["trials"] == 2
    assert checked_trials(model) == 4


def test_the_refresh_runs_ocr_for_every_file_before_its_checks(app_conn, fake_world, monkeypatch):
    """OCR is free and comes before the paid steps, with no time limit; without tesseract it says so."""
    from trialwatch.jobs import refresh
    from trialwatch.trials import pages

    fake, model = fake_world
    monkeypatch.setattr(refresh.ocr, "ocr_available", lambda: False)
    first = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, first)
    assert job.status == "succeeded" and job.result["ocr"]["skipped"] == "tesseract not installed"
    assert checked_trials(model) == 2
    looked = []

    def ocr_nothing(conn, trial_ids, kinds, progress=None, readers=None, seconds=None, should_stop=None):
        looked.append(seconds)
        return pages.OcrResult()

    monkeypatch.setattr(refresh.ocr, "ocr_available", lambda: True)
    monkeypatch.setattr(refresh.pages, "ocr_missing", ocr_nothing)
    second = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, second)
    assert job.status == "succeeded", job.last_error
    assert looked == [None]


def test_ocr_that_fails_in_the_refresh_makes_it_partial_and_is_not_tried_again_with_it(app_conn, fake_world,
                                                                                    monkeypatch):
    from trialwatch.jobs import refresh
    from trialwatch.trials import pages

    def ocr_failing(conn, trial_ids, kinds, progress=None, readers=None, seconds=None, should_stop=None):
        return pages.OcrResult(failed={"aaa": "killed, most likely out of memory"},
                               lasting={"bbb": "TimeoutExpired: tesseract"})

    monkeypatch.setattr(refresh.ocr, "ocr_available", lambda: True)
    monkeypatch.setattr(refresh.pages, "ocr_missing", ocr_failing)
    job_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts) == ("partial", 1), job.last_error
    assert set(job.failures) == {"ocr, aaa", "ocr, bbb"}


def test_a_check_that_failed_is_checked_again_at_the_next_refresh(app_conn, fake_world, monkeypatch):
    """Nothing is left out for an earlier result: a check that failed for any reason is tried again, and a
    failed call's answer is never reused."""
    from trialwatch.checks import evidence

    fake, model = fake_world
    # a lasting failure (before the model is asked): a person used to have to look at these
    failing = [True]
    asked_why = evidence._why_not_asked

    def why_not_asked(*args):
        if failing[0]:
            return "a lasting failure"
        return asked_why(*args)

    monkeypatch.setattr(evidence, "_why_not_asked", why_not_asked)
    first = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, first)
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    assert check_job.result["currency"]["check"]["not_current"] == 2
    assert check_job.result["currency"]["check"]["by_reason"] == {"check failed": 2}
    asked = checked_trials(model)
    # failing alike at the next refresh: the report says it fails each time, worth a person's look
    again = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    check_job = jobs_db.job(app_conn, jobs_db.job(app_conn, again).result["check"]["queued_job"])
    assert check_job.result["currency"]["check"]["by_reason"] == {"check failed again, as before the refresh": 2}
    failing[0] = False
    second = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, second)
    assert job.result["check"]["trials"] == 2, line_texts(app_conn, second)
    assert checked_trials(model) == asked + 2
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    assert check_job.result["currency"]["not_current"] == 0


def test_a_file_that_cannot_be_read_makes_the_refresh_partial_without_a_retry(app_conn, fake_world, monkeypatch):
    # 2022-501485-22-00 (2026-11-25): one PDF CTIS publishes cut short failed every refresh, and each
    # failed refresh was tried again, though reading the same bytes can only fail the same way
    def cut_short(content):
        raise ValueError("Stream has ended unexpectedly")

    monkeypatch.setattr("trialwatch.trials.pages.extract_pages", cut_short)
    job_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts, job.last_error) == ("partial", 1, "2 left to a person"), line_texts(app_conn, job_id)
    # its page still lists them, for a person to look at
    assert len(job.failures) == 2
    for name, why in job.failures.items():
        assert name.startswith("transfer ctis, ") and "/file " in name and "Stream has ended" in why
    assert len(job.result["transfer ctis"]["left_to_people"]) == 2
    assert any("left to a person" in line for line in line_texts(app_conn, job_id))


def test_a_failed_transfer_fails_the_attempt_and_the_next_carries_on(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    original = fake.retrieve

    def broken_for_ct2(ct_number):
        if ct_number == CT_2:
            raise httpx.ConnectError("CTIS is down")
        return original(ct_number)

    fake.retrieve = broken_for_ct2
    job_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert (job.status, job.attempts) == ("queued", 1)
    assert job.last_error.startswith("1 failed: transfer ctis, ") and "CTIS is down" in job.last_error
    # what failed, item by item, for its page: the trial, what went wrong, and a transfer to redo it
    assert list(job.failures) == [f"transfer ctis, {CT_2}/record"]
    from trialwatch.jobs import failures

    [item] = failures.failed_items(app_conn, job)
    assert (item.label, item.problems[0][0]) == (CT_2, "record") and "CTIS is down" in item.problems[0][1]
    assert item.redo == {"step": "transfer", "source": "ctis", "key_text": CT_2, "recheck": "true"}
    # the transfer counted its trials as it went
    assert job.progress_total is not None and job.progress_done == job.progress_total
    # the trial that came in was still checked
    assert checked_trials(model) == 1

    # CTIS is back: the next attempt does not list the source again, and transfers and checks the rest
    fake.retrieve = original
    due_now(app_conn, job_id)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    assert "— sync ctis: synced in an earlier attempt" in line_texts(app_conn, job_id)
    # the retry transfers what this refresh has not yet (the other is current since it began); it checks
    # every ready trial, the one checked before answered from its record
    assert job.result["transfer ctis"]["trials"] == 1 and job.result["check"]["trials"] == 2
    assert checked_trials(model) == 2


# --- the spending cap ----------------------------------------------------------------------------

def test_an_automatic_check_over_the_cap_stops_and_a_persons_still_runs(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    core.act_as(app_conn, "ada@test.example")
    costs_db.set_monthly_cap(app_conn, Decimal("0"))
    automatic = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"}, actor=db.SYSTEM_ACTOR,
                      automatic=True)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, automatic)
    # it stops, it is not held to go on later (ADR-010)
    assert job.status == "failed" and job.last_error.startswith("stopped: this month's spend reached")
    assert checked_trials(model) == 0
    manual = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"}, actor="ada@test.example")
    work(app_conn, monkeypatch)
    assert jobs_db.job(app_conn, manual).status == "succeeded"
    assert checked_trials(model) == 1
    # a raised cap does not bring the stopped job back: the next refresh does its work
    costs_db.set_monthly_cap(app_conn, Decimal("100"))
    work(app_conn, monkeypatch)
    assert jobs_db.job(app_conn, automatic).status == "failed"
    assert checked_trials(model) == 1


# --- automatic publishing is TrialWatch's --------------------------------------------------------

def test_a_finished_runs_judgements_are_public_with_their_agreement(conn, monkeypatch):
    from trialwatch.checks import publishing
    from test_evidence import start_a_run

    trial = seed(conn)
    run_id = start_a_run(conn)
    conn.execute("INSERT INTO checks.judgement (run_id, trial_id, label, parts) VALUES (%s, %s, 'full', '{}')",
                 (run_id, trial))
    conn.execute("UPDATE checks.run SET status = 'succeeded', finished_at = now() WHERE id = %s", (run_id,))
    person = core.current_actor(conn)
    assert publishing.publish_run(conn, run_id) == [trial]
    # nobody publishes: the run's finishing does; it records how its kind agreed with gold labels
    agreement = conn.execute("SELECT agreement->>'basis' FROM checks.judgement WHERE run_id = %s", (run_id,)).fetchone()
    assert "gold items agreed" in agreement[0]
    # the session writes as before afterwards
    assert core.current_actor(conn) == person
    name = conn.execute("SELECT kind, name FROM core.actor WHERE id = 1").fetchone()
    assert name == ("process", "trialwatch")


# --- the pages -----------------------------------------------------------------------------------

def test_staff_see_jobs_spend_and_costs_and_the_public_does_not(app_conn, fake_world, monkeypatch, admin_client):
    from fastapi.testclient import TestClient

    from trialwatch.web import app as web

    trial = seed(app_conn)
    done = queue(app_conn, "check", {"trial_ids": [trial], "config": "default", "mode": "direct"},
                 actor="admin@test.example")
    failed = queue(app_conn, "sync", {"source": "nowhere"}, actor="admin@test.example")
    work(app_conn, monkeypatch)
    assert jobs_db.job(app_conn, failed).status == "failed"
    run_id = jobs_db.job(app_conn, done).result["check_run"]
    page = admin_client.get("/admin/jobs")
    assert page.status_code == 200
    assert "1 job needs attention" in page.text and "no source &#39;nowhere&#39; is registered" in page.text and "Try again" in page.text
    assert "weekly-refresh" in page.text
    job_page = admin_client.get(f"/jobs/{done}")
    assert job_page.status_code == 200 and f"/runs/{run_id}" in job_page.text and "$0.0001" in job_page.text
    progress = admin_client.get(f"/jobs/{done}/progress").json()
    assert progress["status"] == "succeeded" and progress["cost"] == "$0.0001"
    spend = admin_client.get("/admin/spend")
    assert spend.status_code == 200 and "$0.0001" in spend.text and "/admin/health" in spend.text
    capped = admin_client.post("/admin/spend/cap", data={"cap": "$25"}, follow_redirects=False)
    assert capped.status_code == 303 and costs_db.monthly_cap(app_conn) == Decimal("25")
    bad = admin_client.post("/admin/spend/cap", data={"cap": "lots"}, follow_redirects=False)
    assert "not%20an%20amount" in bad.headers["location"]
    schedule_id = jobs_db.schedules(app_conn)[0].id
    moved = admin_client.post(f"/admin/schedules/{schedule_id}", follow_redirects=False,
                              data={"frequency": "weekly", "weekday": "3", "hour_utc": "5", "enabled": "true"})
    assert moved.status_code == 303
    schedule = jobs_db.schedule(app_conn, schedule_id)
    assert (schedule.frequency, schedule.weekday, schedule.hour_utc, schedule.enabled) == ("weekly", 3, 5, True)
    assert schedule.next_run_at.isoweekday() == 3 and schedule.next_run_at.hour == 5
    assert admin_client.get("/").status_code == 200
    assert "$0.0001" in admin_client.get(f"/runs/{run_id}").text
    # the public sees the run, not what it cost, and no jobs or spend
    public = TestClient(web.app)
    assert "$0.0001" not in public.get(f"/runs/{run_id}").text
    assert public.get("/admin/spend").status_code == 401 and public.get("/admin/jobs").status_code == 401


# --- schedules -----------------------------------------------------------------------------------

def test_schedules_start_switched_off(app_conn):
    """A fresh database never starts paid work by itself: an admin switches a schedule on."""
    assert [s.enabled for s in jobs_db.schedules(app_conn)] == [False]
    assert jobs_db.take_due_schedule(app_conn) is None


def test_a_schedule_runs_daily_weekly_or_monthly(app_conn):
    core.act_as(app_conn, "test-person")
    schedule_id = jobs_db.schedules(app_conn)[0].id
    now = app_conn.execute("SELECT now()").fetchone()[0]
    jobs_db.set_schedule(app_conn, schedule_id, frequency="daily", weekday=1, hour_utc=4, enabled=True)
    daily = jobs_db.schedule(app_conn, schedule_id).next_run_at
    assert daily.hour == 4 and timedelta(0) < daily - now <= timedelta(days=1)
    jobs_db.set_schedule(app_conn, schedule_id, frequency="weekly", weekday=5, hour_utc=4, enabled=True)
    weekly = jobs_db.schedule(app_conn, schedule_id).next_run_at
    assert weekly.isoweekday() == 5 and timedelta(0) < weekly - now <= timedelta(days=7)
    jobs_db.set_schedule(app_conn, schedule_id, frequency="monthly", weekday=5, hour_utc=4, enabled=True)
    monthly = jobs_db.schedule(app_conn, schedule_id).next_run_at
    assert (monthly.day, monthly.hour) == (1, 4) and timedelta(0) < monthly - now <= timedelta(days=31)
    # when it comes due, the next time moves on by its frequency
    app_conn.execute("UPDATE jobs.schedule SET frequency = 'daily', next_run_at = now() - interval '1 minute'")
    due = jobs_db.take_due_schedule(app_conn)
    assert due is not None and timedelta(0) < due.next_run_at - now <= timedelta(days=1)


def test_an_admin_starts_stops_and_reschedules_a_schedule(app_conn, admin_client):
    schedule_id = jobs_db.schedules(app_conn)[0].id
    page = admin_client.get("/admin/jobs").text
    assert "Start</button>" in page and 'name="frequency"' in page
    assert admin_client.post(f"/admin/schedules/{schedule_id}/switch", data={"enabled": "true"},
                             follow_redirects=False).status_code == 303
    assert jobs_db.schedule(app_conn, schedule_id).enabled
    assert "Stop</button>" in admin_client.get("/admin/jobs").text
    admin_client.post(f"/admin/schedules/{schedule_id}", data={"frequency": "daily", "weekday": "1", "hour_utc": "6",
                                                               "enabled": "true"})
    schedule = jobs_db.schedule(app_conn, schedule_id)
    assert (schedule.frequency, schedule.hour_utc, schedule.enabled) == ("daily", 6, True)
    assert "every day at 06:00" in admin_client.get("/admin/jobs").text
    bad = admin_client.post(f"/admin/schedules/{schedule_id}", follow_redirects=False,
                            data={"frequency": "hourly", "weekday": "1", "hour_utc": "6"})
    assert "error=" in bad.headers["location"]
    admin_client.post(f"/admin/schedules/{schedule_id}/switch")
    schedule = jobs_db.schedule(app_conn, schedule_id)
    assert not schedule.enabled and schedule.frequency == "daily"


def test_only_admins_change_schedules(app_conn):
    from conftest import signed_in_client
    from fastapi.testclient import TestClient

    from trialwatch.web import app as web

    schedule_id = jobs_db.schedules(app_conn)[0].id
    moderator = signed_in_client(app_conn, "moderator")
    assert moderator.post(f"/admin/schedules/{schedule_id}/switch", data={"enabled": "true"}).status_code == 403
    assert TestClient(web.app).post(f"/admin/schedules/{schedule_id}/switch").status_code == 401
    assert not jobs_db.schedule(app_conn, schedule_id).enabled


def test_a_refresh_shows_its_steps_on_its_page(app_conn, fake_world, monkeypatch, admin_client):
    job_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    page = admin_client.get(f"/jobs/{job_id}")
    assert page.status_code == 200
    assert "Refresh: sync, transfer what changed" in page.text
    assert "— sync ctis" in page.text and "— transfer ctis" in page.text and "— check" in page.text
    running = admin_client.get("/admin/jobs?tab=active")
    assert running.status_code == 200 and "Running" in running.text


def test_a_transfer_asked_to_recheck_keeps_it_in_its_params():
    from trialwatch.jobs.routes import JobRequest, job_params

    kind, params = job_params(JobRequest(step="transfer", source="ctis", which="stale", recheck=True))
    assert (kind, params) == ("transfer", {"source": "ctis", "which": "stale", "recheck": True})
    _, plain = job_params(JobRequest(step="transfer", source="ctis", which="stale"))
    assert "recheck" not in plain


# The worker when a job hangs or the database goes away


def test_a_job_that_stops_moving_is_stopped_by_its_heartbeat(database_url):
    import threading
    from datetime import timedelta

    from trialwatch.jobs import worker as job_worker

    stopped = threading.Event()
    heartbeat = job_worker.Heartbeat(0, "test-worker", stuck=timedelta(seconds=0.3), on_stuck=stopped.set,
                                     every=timedelta(seconds=0.05))
    with heartbeat:
        assert stopped.wait(5)


def test_a_slow_job_that_keeps_moving_is_not_stopped(database_url):
    import threading
    import time
    from datetime import timedelta

    from trialwatch import progress
    from trialwatch.jobs import worker as job_worker

    stopped = threading.Event()
    heartbeat = job_worker.Heartbeat(0, "test-worker", stuck=timedelta(seconds=0.5), on_stuck=stopped.set,
                                     every=timedelta(seconds=0.05))
    with heartbeat:
        for number in range(15):
            progress.beat(f"file {number}")
            time.sleep(0.1)
    assert not stopped.is_set()


def test_a_heartbeat_whose_database_session_ended_connects_again(database_url):
    import time
    from datetime import timedelta

    import psycopg

    from trialwatch import progress
    from trialwatch.jobs import worker as job_worker

    heartbeat = job_worker.Heartbeat(0, "test-worker", stuck=timedelta(minutes=5), on_stuck=lambda: None,
                                     every=timedelta(seconds=0.05))
    with heartbeat:
        progress.beat("working")
        deadline = time.monotonic() + 5
        while heartbeat.backend_pid is None and time.monotonic() < deadline:
            time.sleep(0.02)
        first = heartbeat.backend_pid
        with psycopg.connect(database_url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (first,))
        deadline = time.monotonic() + 10
        while heartbeat.backend_pid == first and time.monotonic() < deadline:
            progress.beat("working")
            time.sleep(0.05)
        assert heartbeat.backend_pid not in (None, first)


def test_the_worker_connects_again_when_its_database_goes_away(monkeypatch, database_url):
    import psycopg

    from trialwatch.jobs import worker as job_worker

    calls = []

    def work(queue, worker, once, should_stop, ran):
        calls.append(queue.info.backend_pid)
        if len(calls) == 1:
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        ran[0] += 2

    slept = []
    monkeypatch.setattr(job_worker, "_work", work)
    assert job_worker.run(sleep=slept.append) == 2
    assert len(calls) == 2 and slept == [2.0]


def test_a_statement_of_a_job_that_runs_too_long_fails(database_url):
    from datetime import timedelta

    import psycopg
    import pytest

    from trialwatch import db
    from trialwatch.db import jobs as jobs_db

    with db.connect_system() as conn:
        jobs_db.limit_statements(conn, timedelta(milliseconds=100))
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn.execute("SELECT pg_sleep(2)")


def test_a_job_whose_queue_connection_went_away_keeps_working():
    from types import SimpleNamespace

    import psycopg

    from trialwatch.jobs.steps import JobContext

    class Gone:
        def execute(self, *args, **kwargs):
            raise psycopg.OperationalError("the connection is closed")

    ctx = JobContext(Gone(), SimpleNamespace(id=7, attempts=1, automatic=False))
    ctx.add("1/3 a trial: complete")  # not written, not raised
    assert ctx.should_stop() is False



# A job's page: how far it is, what failed, and its lines a page at a time


def test_a_jobs_timing_says_how_far_it_is_and_how_long_is_left():
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from trialwatch.jobs.routes import duration, job_timing

    now = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    running = SimpleNamespace(status="running", started_at=now - timedelta(hours=2), attempt_started_at=now - timedelta(minutes=30),
                              finished_at=None, heartbeat_at=now, progress_done=100, progress_total=400)
    timing = job_timing(running, now)
    assert (timing.percent, timing.attempt_seconds, timing.left_seconds) == (25, 1800, 5400)
    assert (duration(timing.total_seconds), duration(timing.left_seconds), duration(45)) == ("2 h 0 min", "1 h 30 min", "45 s")
    not_counted = SimpleNamespace(**{**vars(running), "progress_done": None, "progress_total": None})
    assert (job_timing(not_counted, now).percent, job_timing(not_counted, now).left_seconds) == (None, None)


def test_a_check_and_a_refresh_name_their_failed_trials_to_look_at_and_redo(app_conn):
    from types import SimpleNamespace

    from trialwatch.jobs import failures

    trial = seed(app_conn)
    name = core.trial_names(app_conn, [trial])[trial]
    check = SimpleNamespace(kind="check", params={"config": "default"}, failures={name: "RateLimitError: busy"})
    [item] = failures.failed_items(app_conn, check)
    assert (item.trial_id, item.redo) == (trial, {"step": "evidence", "trial_ids": str(trial), "config": "default"})
    refresh = SimpleNamespace(kind="refresh", params={}, failures={
        "transfer ctis, 2025-000001-01-00/document a": "too large", "transfer ctis, 2025-000001-01-00/file b": "broken",
        "transfer ctis, 2025-000002-01-00/record": "down", "annotate": "OverloadedError",
    })
    items = failures.failed_items(app_conn, refresh)
    assert [(i.label, len(i.problems)) for i in items] == [
        ("2025-000001-01-00", 2), ("2025-000002-01-00", 1), ("annotate", 1)]
    assert items[0].redo["step"] == "transfer" and items[2].redo is None
    refresh = SimpleNamespace(kind="refresh", params={}, failures={f"items, {name}": "RateLimitError: busy"})
    [item] = failures.failed_items(app_conn, refresh)
    assert item.redo == {"step": "evidence", "trial_ids": str(trial), "config": "annex-iv"}
    transfer = SimpleNamespace(kind="transfer", params={"source": "ctis"}, failures={
        "2025-000001-01-00/record": "down", "2025-000002-01-00/record": "down", "run": "interrupted"})
    assert failures.redo_all(transfer, failures.failed_items(app_conn, transfer))["key_text"] == (
        "2025-000001-01-00 2025-000002-01-00")


def test_a_jobs_page_shows_its_lines_a_page_at_a_time_and_only_problems_on_asking(app_conn, admin_client):
    job_id = queue(app_conn, "sync", {"source": "ctis"}, actor="admin@test.example")
    for number in range(1, 451):
        text = f"line {number}"
        if number % 100 == 0:
            text = f"line {number}: failed: something broke"
        jobs_db.add_line(app_conn, job_id, 1, text)
    latest = admin_client.get(f"/jobs/{job_id}")
    assert latest.status_code == 200
    # the latest page: lines 401-450 of three pages of 200
    assert "page 3 of 3" in latest.text and "line 401\n" in latest.text and "line 450\n" in latest.text
    assert "line 400:" not in latest.text
    first = admin_client.get(f"/jobs/{job_id}?page=1")
    assert "line 1\n" in first.text and "line 201\n" not in first.text
    problems = admin_client.get(f"/jobs/{job_id}?problems=true")
    assert "(4 that say something went wrong)" in problems.text and "line 7\n" not in problems.text
    polled = admin_client.get(f"/jobs/{job_id}/progress?after=0").json()
    assert len(polled["lines"]) == 450 and polled["more"] is False


def test_a_finished_jobs_page_offers_to_redo_what_failed(app_conn, admin_client):
    job_id = queue(app_conn, "transfer", {"source": "ctis", "keys": ["2025-000001-01-00", "2025-000002-01-00"]},
                   actor="admin@test.example")
    jobs_db.record_attempt(app_conn, job_id, {"2025-000001-01-00/document a": "too large to download: 400 MB",
                                              "2025-000002-01-00/record": "ReadTimeout"}, (2, 2))
    page = admin_client.get(f"/jobs/{job_id}")
    assert "What failed" in page.text and "too large to download: 400 MB" in page.text
    assert page.text.count(">Transfer again<") == 2 and "Transfer all 2 again" in page.text
    assert "<b>2</b> of 2 done · 100%" in page.text


def test_a_partial_job_says_what_did_not_succeed_in_the_list(app_conn, admin_client):
    job_id = queue(app_conn, "transfer", {"source": "ctis", "keys": ["2025-000001-01-00"]}, actor="admin@test.example")
    jobs_db.record_attempt(app_conn, job_id, {"2025-000001-01-00/file 9626e32b175a": "the file is cut short"}, (1, 1))
    jobs_db.finish(app_conn, job_id, "partial", {}, "1 left to a person")
    page = admin_client.get("/admin/jobs?tab=ended").text
    assert f'<a href="/jobs/{job_id}#failed">1 did not succeed</a>' in page
    assert "needs attention" not in page
    assert "What did not succeed" in admin_client.get(f"/jobs/{job_id}").text


# --- jobs waiting on a Message Batch (ADR-009) -----------------------------------------------------

def test_a_waiting_job_lets_the_worker_run_others(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    model.client.batches.polls_before_end = 1
    check = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    sync = queue(app_conn, "sync", {"source": "ctis"}, priority=200)
    assert worker.run(once=True) == 2
    assert jobs_db.job(app_conn, check).status == "waiting"
    assert jobs_db.job(app_conn, sync).status == "succeeded"
    run = app_conn.execute("SELECT status FROM checks.run WHERE job_id = %s", (check,)).fetchone()
    assert run == ("waiting",)
    # its batch is not answered yet: asked about again later
    assert answer_batches(app_conn) == []
    job = jobs_db.job(app_conn, check)
    assert job.status == "waiting" and job.wait_until > datetime.now(UTC)
    # then it is, and the job goes on
    assert answer_batches(app_conn) == [check]
    worker.run(once=True)
    job = jobs_db.job(app_conn, check)
    assert (job.status, job.attempts, job.waiting_on) == ("succeeded", 1, None)
    assert "batch" not in job.result


def test_a_waiting_job_cancelled_cancels_its_batch_and_keeps_what_was_answered(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    model.client.batches.polls_before_end = 1
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    assert jobs_db.request_cancel(app_conn, job_id) == "waiting"
    answer_batches(app_conn)
    assert model.client.batches.cancelled == ["msgbatch_1"]
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "cancelled"
    # the answer it had paid for is recorded, though no trial was judged from it
    calls = app_conn.execute("SELECT NOT (request ? 'messages'), tier FROM core.llm_call WHERE job_id = %s",
                             (job_id,)).fetchall()
    assert calls == [(True, "batch")]
    run = app_conn.execute("SELECT status FROM checks.run WHERE job_id = %s", (job_id,)).fetchone()
    assert run == ("stopped",)


def test_an_automatic_check_stops_before_a_batch_the_cap_cannot_pay(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    costs_db.set_monthly_cap(app_conn, Decimal("0.000001"))
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"}, actor=db.SYSTEM_ACTOR,
                   automatic=True)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "failed" and job.last_error.startswith("stopped: this month's spend reached")
    assert model.client.batches.sent == []
    # its run ended with it
    [run_id] = jobs_db.runs_of(app_conn, job_id).check_runs
    assert checks_db.run_identity(app_conn, run_id).status == "stopped"


def test_a_refresh_fails_loudly_while_a_check_of_an_earlier_one_is_open(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    model.client.batches.polls_before_end = 100
    first = refresh_job(app_conn)
    worker.run(once=True)
    check_job = jobs_db.job(app_conn, first).result["check"]["queued_job"]
    assert jobs_db.job(app_conn, check_job).status == "waiting"
    second = refresh_job(app_conn)
    worker.run(once=True)
    job = jobs_db.job(app_conn, second)
    assert job.result["check"]["open_job"] == check_job and "queued_job" not in job.result["check"]
    # never expected (a batch ends within a day): the refresh fails its attempt and is tried again later
    assert job.status == "queued" and "still open" in job.last_error


def test_a_refresh_retry_goes_on_with_the_jobs_its_earlier_attempt_queued(app_conn, fake_world, monkeypatch):
    """A refresh attempt that failed (a source, say) has queued its tagging and check jobs already: its retry
    finds them open and goes on with them, rather than failing as if an earlier refresh's were stuck."""
    fake, model = fake_world
    model.client.batches.polls_before_end = 100
    first = refresh_job(app_conn)
    worker.run(once=True)
    job = jobs_db.job(app_conn, first)
    check_job = job.result["check"]["queued_job"]
    # tried again: the same refresh (its `since` kept), its check job still waiting on its batch
    ctx = steps.Context(lambda line: None)
    ctx.job = job
    params = {"trial_ids": [1, 2], "since": job.result["since"], "config": "default"}
    again = refresh.queue_step(ctx, app_conn, "check", params, 2)
    assert again.broken is None and again.result["queued_job"] == check_job

    other = refresh.queue_step(ctx, app_conn, "check", {**params, "since": "2000-01-01T00:00:00+00:00"}, 2)
    assert other.broken is not None and "earlier refresh" in other.broken


def test_the_refresh_asks_for_the_24_items_once_a_monthly_limit_is_set(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    without = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, without)
    assert job.result["items"] == {"trials": 0, "skipped": "no monthly spending limit"}
    assert checked_trials(model) == 2
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    assert check_job.result["currency"]["items_asked"] is False
    assert any("items: not asked" in line for line in line_texts(app_conn, check_job.id))

    costs_db.set_monthly_cap(app_conn, Decimal("25"))
    refresh_id = refresh_job(app_conn)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, refresh_id)
    assert job.status == "succeeded", job.last_error
    items_job = jobs_db.job(app_conn, job.result["items"]["queued_job"])
    assert items_job.id != job.result["check"]["queued_job"] and items_job.params["config"] == "annex-iv"
    assert items_job.status == "succeeded" and items_job.automatic, items_job.last_error
    # the default check was answered from its records; the 24 items are asked of both trials
    asked = app_conn.execute("SELECT requirements, count(*) FROM checks.judgement_current GROUP BY 1 ORDER BY 1")
    assert asked.fetchall() == [("annex-iv", 2), ("eu-ctr-results", 2)]
    # whichever job ends last, the report is about both
    check_job = jobs_db.job(app_conn, job.result["check"]["queued_job"])
    last = items_job
    if check_job.finished_at > items_job.finished_at:
        last = check_job
    report = last.result["currency"]
    assert report["items_asked"] is True and report["items"]["not_current"] == 0 and report["check"]["not_current"] == 0

    # the next one asks nothing again
    before = checked_trials(model)
    refresh_job(app_conn)
    work(app_conn, monkeypatch)
    assert checked_trials(model) == before


def test_the_24_items_stop_at_the_monthly_limit(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    costs_db.set_monthly_cap(app_conn, Decimal("0"))
    refresh_job(app_conn)
    work(app_conn, monkeypatch)
    assert checked_trials(model) == 0


def test_the_currency_report_is_written_once_by_the_refreshs_last_job_to_end(app_conn):
    """While the refresh runs, a job it queued that ends leaves the report to it; of jobs ending at once, the
    one that decides second writes it, since the first marked itself as ending."""
    from trialwatch.jobs import currency

    since = datetime.now(UTC).isoformat()
    the_refresh = refresh_job(app_conn)
    params = {"trial_ids": [], "since": since, "refresh": the_refresh}
    tagging = queue(app_conn, "annotate", params, actor=db.SYSTEM_ACTOR, automatic=True)
    checking = queue(app_conn, "check", params, actor=db.SYSTEM_ACTOR, automatic=True)
    ctx = steps.Context(lambda line: None)
    written = []
    for job_id in (tagging, checking, the_refresh):
        ctx.job = jobs_db.job(app_conn, job_id)
        result = {}
        currency.write_if_last(ctx, app_conn, {"since": since}, result)
        written.append("currency" in result)
    # the refresh, still running when its jobs ended, decides last and writes it, once
    assert written == [False, False, True]


def test_a_refresh_check_job_that_fails_for_good_keeps_the_currency_report_in_its_result(app_conn, fake_world,
                                                                                       monkeypatch):
    from trialwatch.checks import evidence

    fake, model = fake_world
    trial = seed(app_conn)

    def bad_key(*args, **kwargs):
        raise retry.PermanentError("AuthenticationError: invalid x-api-key")

    monkeypatch.setattr(evidence, "run_batched", bad_key)
    since = datetime.now(UTC).isoformat()
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default", "since": since},
                   actor=db.SYSTEM_ACTOR, automatic=True)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "failed" and "currency" in job.result, (job.last_error, job.result)


def test_a_check_job_stopped_by_the_cap_still_writes_the_refreshs_currency_report(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    costs_db.set_monthly_cap(app_conn, Decimal("0.000001"))
    since = datetime.now(UTC).isoformat()
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default", "since": since},
                   actor=db.SYSTEM_ACTOR, automatic=True)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "failed" and job.last_error.startswith("stopped:")
    # what the cap kept it from is named: the trial was not checked
    assert job.result["currency"]["check"]["not_current"] == 1, job.result


def test_staff_see_a_waiting_job_its_batch_and_what_batches_saved(app_conn, fake_world, monkeypatch, admin_client):
    fake, model = fake_world
    trial = seed(app_conn)
    model.client.batches.polls_before_end = 1
    # a person may want the answers now, at list price
    response = admin_client.post("/jobs", data={"step": "evidence", "trial_ids": [str(trial)], "now": "true"},
                                 follow_redirects=False)
    assert response.status_code == 303
    now_job = jobs_db.recent_jobs(app_conn)[0]
    assert now_job.params["mode"] == "direct"
    jobs_db.finish(app_conn, now_job.id, "cancelled", {})
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    page = admin_client.get(f"/jobs/{job_id}").text
    assert "Waiting on Anthropic:" in page and "msgbatch_1" in page and "Cancel its batch" in page
    answer_batches(app_conn)
    answer_batches(app_conn)
    worker.run(once=True)
    spend = admin_client.get("/admin/spend").text
    assert "In batches this month" in spend and "1 calls, about $0.0000 saved" in spend


# --- review of PR 4: waiting, holding and cancelling batched jobs ----------------------------------

def test_an_automatic_job_stopped_for_its_batch_estimate_is_not_resumed(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    # room for something, not for this batch
    costs_db.set_monthly_cap(app_conn, Decimal("0.000001"))
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"}, actor=db.SYSTEM_ACTOR,
                   automatic=True)
    worker.run(once=True)
    assert jobs_db.job(app_conn, job_id).status == "failed"
    costs_db.set_monthly_cap(app_conn, Decimal("10"))
    worker.housekeeping(app_conn)
    assert jobs_db.job(app_conn, job_id).status == "failed"


def test_a_failed_first_round_goes_on_with_the_same_run(app_conn, fake_world, monkeypatch):
    import anthropic

    fake, model = fake_world
    trial = seed(app_conn)
    overloaded = httpx.Response(529, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages/batches"))
    model.client.batches.create_error = anthropic.InternalServerError("overloaded", response=overloaded, body=None)
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "queued" and "run_id" in job.result["batch"]
    first_run = job.result["batch"]["run_id"]
    due_now(app_conn, job_id)
    work(app_conn, monkeypatch)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "succeeded", job.last_error
    assert jobs_db.runs_of(app_conn, job_id).check_runs == [first_run]


def test_a_queued_batched_job_cancelled_still_records_its_answers(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    answer_batches(app_conn)
    assert jobs_db.job(app_conn, job_id).status == "queued"
    # cancelled before a worker takes it: it runs once more to record what its batch answered
    assert jobs_db.request_cancel(app_conn, job_id) == "queued"
    worker.run(once=True)
    job = jobs_db.job(app_conn, job_id)
    assert job.status == "cancelled"
    calls = app_conn.execute("SELECT count(*) FROM core.llm_call WHERE job_id = %s", (job_id,)).fetchone()
    assert calls == (1,)


def test_a_waiting_job_whose_batch_is_gone_fails_and_a_cancelled_one_ends(app_conn, fake_world, monkeypatch):
    import anthropic

    fake, model = fake_world
    trial = seed(app_conn)
    model.client.batches.polls_before_end = 100
    gone = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    missing = httpx.Response(404, request=httpx.Request("GET", "https://api.anthropic.com/v1/messages/batches/x"))
    model.client.batches.retrieve_error = anthropic.NotFoundError("not found", response=missing, body=None)
    answer_batches(app_conn)
    job = jobs_db.job(app_conn, gone)
    assert job.status == "failed" and "could not be reached" in job.last_error
    # a passing error keeps a job waiting, unless a person cancelled it
    overloaded = httpx.Response(529, request=httpx.Request("GET", "https://api.anthropic.com/v1/messages/batches/x"))
    model.client.batches.retrieve_error = None
    second = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    model.client.batches.retrieve_error = anthropic.InternalServerError("overloaded", response=overloaded, body=None)
    answer_batches(app_conn)
    assert jobs_db.job(app_conn, second).status == "waiting"
    jobs_db.request_cancel(app_conn, second)
    answer_batches(app_conn)
    assert jobs_db.job(app_conn, second).status == "cancelled"


def test_a_batch_past_the_longest_is_cancelled_not_woken(app_conn, fake_world, monkeypatch):
    fake, model = fake_world
    trial = seed(app_conn)
    model.client.batches.polls_before_end = 100
    job_id = queue(app_conn, "check", {"trial_ids": [trial], "config": "default"})
    worker.run(once=True)
    app_conn.execute("UPDATE core.llm_batch SET submitted_at = now() - interval '26 hours'")
    assert answer_batches(app_conn) == []
    assert model.client.batches.cancelled == ["msgbatch_1"]
    assert jobs_db.job(app_conn, job_id).status == "waiting"


def test_waiting_jobs_are_listed_with_the_running_ones():
    from trialwatch.jobs import routes

    assert "waiting" in routes.JOB_TABS["active"][1]

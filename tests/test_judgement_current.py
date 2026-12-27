"""A trial's current judgement (checks.judgement_current): kept in checks.judgement_latest by triggers so a page
finds it by index, by the same rule the view used to work out over the whole history each time: the newest
judgement (by run id) without an error, in a finished run, per requirement set."""

from test_evidence import ANNEX, PROMPT, seed, start_a_run
from test_publication import judged

from trialwatch.db import checks as checks_db

# The rule as the view applied it before the judgements were kept
OLD_RULE = """
    SELECT DISTINCT ON (j.trial_id, r.requirements) j.trial_id, r.requirements, j.run_id
      FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
     WHERE j.error IS NULL AND r.finished_at IS NOT NULL
     ORDER BY j.trial_id, r.requirements, j.run_id DESC
"""


def current(conn):
    return set(conn.execute("SELECT trial_id, requirements, run_id FROM checks.judgement_current").fetchall())


def by_old_rule(conn):
    return set(conn.execute(OLD_RULE).fetchall())


def run_under(conn, requirements):
    return checks_db.start_run(
        conn,
        model="claude-test",
        effort="low",
        prompt=PROMPT.name,
        prompt_sha256=PROMPT.sha256,
        prompt_text=PROMPT.text,
        requirements=requirements,
        requirements_sha256=ANNEX.sha256,
        requirements_text=ANNEX.text,
        params={},
    )


def judge(conn, run_id, trial_id, error=None):
    checks_db.save_judgement(
        conn,
        run_id,
        trial_id,
        parts={},
        label=None if error else "full",
        served_by=[],
        record_id=None,
        document_versions=[],
        duration_ms=1,
        error=error,
    )


def finish(conn, run_id):
    checks_db.finish_run(conn, run_id, status="succeeded", error=None, trials=1, errors=0)


def test_the_kept_current_judgement_follows_the_rule_through_every_change(conn):
    trial = seed(conn)
    first = judged(conn, trial)
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, first)}

    # a newer run that failed on the trial leaves the older judgement current
    judged(conn, trial, error="the model gave up")
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, first)}

    # a run still going is not current until it finishes
    going = judged(conn, trial, finished=False)
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, first)}
    finish(conn, going)
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, going)}

    # another requirement set has its own current judgement
    other = run_under(conn, "another-set")
    judge(conn, other, trial)
    finish(conn, other)
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, going), (trial, "another-set", other)}

    # runs that finish out of order: the newer run's judgement stays current
    older, newer = start_a_run(conn, ANNEX), start_a_run(conn, ANNEX)
    judge(conn, older, trial)
    judge(conn, newer, trial)
    finish(conn, newer)
    finish(conn, older)
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, newer), (trial, "another-set", other)}

    # a judgement added to a run that has finished is current at once
    late = start_a_run(conn, ANNEX)
    finish(conn, late)
    judge(conn, late, trial)
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, late), (trial, "another-set", other)}

    # if a judgement's error were set after all, the trial's current one is found again from the rest
    conn.execute(
        "UPDATE checks.judgement SET error = 'found later', label = NULL WHERE run_id = %s AND trial_id = %s",
        (late, trial),
    )
    assert current(conn) == by_old_rule(conn) == {(trial, ANNEX.name, newer), (trial, "another-set", other)}


def test_a_confirmed_or_withdrawn_judgement_is_still_the_current_one(conn):
    trial = seed(conn)
    first = judged(conn, trial)
    confirming = start_a_run(conn, ANNEX)
    checks_db.confirm(conn, confirming, trial, first)
    finish(conn, confirming)
    row = conn.execute(
        "SELECT run_id, confirmed_by FROM checks.judgement_current WHERE trial_id = %s", (trial,)
    ).fetchone()
    assert row == (first, confirming)

    assert checks_db.withdraw_judgement(conn, first, trial, "a wrong quote")
    row = conn.execute(
        "SELECT run_id, withdrawn_reason FROM checks.judgement_current WHERE trial_id = %s", (trial,)
    ).fetchone()
    assert row == (first, "a wrong quote")
    assert current(conn) == by_old_rule(conn)

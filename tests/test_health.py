"""TrialWatch's own health without Grafana (telemetry.DatabaseExporter, db/health.py, health.py, alerts.py,
/admin/health): each minute's numbers and warnings land in its database, the page and the checks read
them back, and the worker emails the checks that turn bad."""

import logging
from datetime import UTC, datetime, timedelta

from conftest import signed_in_client
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

from trialwatch import alerts, health, telemetry
from trialwatch.db import health as health_db
from trialwatch.jobs import worker

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
# The page reads the last 24 hours before now
DAY = datetime.now(UTC)


def recorder() -> tuple[MeterProvider, telemetry.LogEventsWaiting]:
    """A meter provider of the test's own whose reader writes to the database (as setup() does), and the
    log handler whose lines it writes with them."""
    log_events = telemetry.LogEventsWaiting("trialwatch-test")
    exporter = telemetry.DatabaseExporter("trialwatch-test", log_events)
    reader = PeriodicExportingMetricReader(exporter, export_interval_millis=3_600_000)
    return MeterProvider(metric_readers=[reader]), log_events


def test_a_minutes_numbers_and_warnings_are_written_to_the_database(app_conn):
    provider, log_events = recorder()
    meter = provider.get_meter("test")
    counter = meter.create_counter("test.calls")
    histogram = meter.create_histogram("test.duration", explicit_bucket_boundaries_advisory=telemetry.SECONDS_BUCKETS)
    counter.add(2, {"outcome": "ok"})
    counter.add(1, {"outcome": "error"})
    histogram.record(0.2, {"route": "/trials/{trial_id}"})
    histogram.record(3.0, {"route": "/trials/{trial_id}"})
    logger = logging.getLogger("trialwatch.test_health")
    logger.addHandler(log_events)
    try:
        logger.info("not kept: info")
        logger.warning("kept: a warning")
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("kept: an error")
    finally:
        logger.removeHandler(log_events)
    provider.force_flush()

    since = DAY - timedelta(minutes=5)
    calls = health_db.totals(app_conn, "test.calls", since, "outcome")
    assert [(row.key, row.value) for row in calls] == [("ok", 2.0), ("error", 1.0)]
    timings = health.timings(app_conn, "test.duration", since, "route")
    assert len(timings) == 1 and timings[0].key == "/trials/{trial_id}" and timings[0].count == 2
    assert abs(timings[0].mean - 1.6) < 1e-9 and timings[0].p95 == 5
    lines = health_db.recent_log_events(app_conn, since)
    assert [line.level for line in lines] == ["ERROR", "WARNING"]
    assert "ValueError: boom" in lines[0].exception and lines[1].message == "kept: a warning"
    assert len(log_events.waiting) == 0

    # the next minute counted nothing: nothing more is written
    provider.force_flush()
    assert len(health_db.totals(app_conn, "test.calls", since, "outcome")) == 2
    provider.shutdown()


def point(
    name: str, at: datetime, attributes: dict, value: float, count: int | None = None, buckets: list[int] | None = None
) -> health_db.Point:
    bounds = None
    if buckets is not None:
        bounds = list(telemetry.SECONDS_BUCKETS)
    return health_db.Point(at, "trialwatch-web", name, attributes, value, count, bounds, buckets)


def buckets_with(place: int, count: int) -> list[int]:
    buckets = [0] * (len(telemetry.SECONDS_BUCKETS) + 1)
    buckets[place] = count
    return buckets


def test_requests_add_up_by_route_with_their_server_errors_and_95th_percentile(conn):
    answered = {"route": "/find", "method": "GET", "status_class": "2xx"}
    failed_route = {"route": "/find", "method": "GET", "status_class": "5xx"}
    health_db.write_points(
        conn,
        [
            point("trialwatch.http.duration", NOW - timedelta(minutes=2), answered, 9.0, 90, buckets_with(4, 90)),
            point("trialwatch.http.duration", NOW - timedelta(minutes=1), failed_route, 10.0, 10, buckets_with(9, 10)),
            # outside the window
            point("trialwatch.http.duration", NOW - timedelta(hours=2), failed_route, 1.0, 1, buckets_with(0, 1)),
        ],
    )
    found = health.timings(conn, "trialwatch.http.duration", NOW - timedelta(hours=1), "route", "status_class", "5xx")
    assert len(found) == 1
    row = found[0]
    # 90 of 100 took at most 0.1 s, the 10 that failed at most 5 s: the 95th is in the 5 s bucket
    assert row.count == 100 and row.failed == 10 and abs(row.mean - 0.19) < 1e-9 and row.p95 == 5
    assert health.percentile([1.0], [0, 3]) == float("inf") and health.percentile([1.0], [0, 0]) is None


def test_the_checks_say_what_is_wrong(conn):
    found = {check.key: check for check in health.checks(conn, NOW)}
    # no heartbeat was ever written in the test database's past ... until one is
    assert not found["worker"].ok and "never" in found["worker"].detail
    # written a minute ago, but its value says the worker last beat an hour ago: a hung worker whose exporter
    # still writes
    hung = (NOW - timedelta(hours=1)).timestamp()
    health_db.write_points(conn, [point("trialwatch.worker.heartbeat", NOW - timedelta(minutes=1), {}, hung)])
    assert not health.worker_alive(conn, NOW).ok
    beat = (NOW - timedelta(minutes=1)).timestamp()
    health_db.write_points(conn, [point("trialwatch.worker.heartbeat", NOW, {}, beat)])
    health_db.write_points(
        conn,
        [
            point(
                "trialwatch.http.duration",
                NOW - timedelta(minutes=1),
                {"route": "/", "status_class": "5xx"},
                1.0,
                2,
                buckets_with(0, 2),
            ),
            point(
                "trialwatch.http.duration",
                NOW - timedelta(minutes=1),
                {"route": "/", "status_class": "2xx"},
                1.0,
                8,
                buckets_with(0, 8),
            ),
        ],
    )
    found = {check.key: check for check in health.checks(conn, NOW)}
    assert found["worker"].ok
    assert not found["server_errors"].ok and found["server_errors"].detail == "2 of 10 in the last 10 min"
    assert found["spend"].ok and found["spend"].detail == "no cap is set"


def test_the_worker_emails_a_check_once_when_it_turns_bad(app_conn, monkeypatch):
    sent = []

    def send(email, url, recipients, sender):
        sent.append((email, url, recipients))

    monkeypatch.setattr(alerts, "send", send)
    monkeypatch.setenv("TRIALWATCH_ALERT_EMAIL", "admin@test.example")
    monkeypatch.setenv("TRIALWATCH_SMTP_URL", "smtps://alerts%40test.example:secret@mail.test.example")
    health_db.write_points(
        app_conn,
        [
            point(
                "trialwatch.http.duration",
                NOW - timedelta(minutes=1),
                {"route": "/", "status_class": "5xx"},
                1.0,
                5,
                buckets_with(0, 5),
            ),
        ],
    )
    watch = alerts.Watch()
    first = alerts.look(app_conn, watch, NOW, "https://trialwatch.test")
    assert "server_errors" in [check.key for check in first]
    # the worker's own check is never emailed: a stopped worker can't send it
    assert "worker" not in [check.key for check in first]
    assert len(sent) == 1 and sent[0][2] == ["admin@test.example"]
    body = sent[0][0].get_content()
    assert "https://trialwatch.test/admin/health" in body and "5 of 5" in body
    # still bad five minutes later: not again
    assert alerts.look(app_conn, watch, NOW, "https://trialwatch.test") == []
    assert len(sent) == 1
    # good once, then bad again: emailed again
    later = NOW + timedelta(minutes=30)
    assert "server_errors" not in [check.key for check in alerts.look(app_conn, watch, later, "")]
    health_db.write_points(
        app_conn,
        [
            point(
                "trialwatch.http.duration",
                later - timedelta(minutes=1),
                {"route": "/", "status_class": "5xx"},
                1.0,
                1,
                buckets_with(0, 1),
            ),
        ],
    )
    assert "server_errors" in [check.key for check in alerts.look(app_conn, watch, later, "")]


def test_jobs_needing_attention_are_emailed_each_time_there_are_more():
    watch = alerts.Watch()
    bad = health.Check("jobs", "No job needs attention", False, "1 failed", "/admin/jobs")
    assert alerts.newly_bad(watch, [bad], 1) == [bad]
    assert alerts.newly_bad(watch, [bad], 1) == []
    assert alerts.newly_bad(watch, [bad], 2) == [bad]


def test_admins_see_the_health_page_with_what_was_recorded(app_conn):
    health_db.write_points(
        app_conn,
        [
            point(
                "trialwatch.http.duration",
                DAY - timedelta(minutes=1),
                {"route": "/trials/{trial_id}", "status_class": "2xx"},
                0.5,
                5,
                buckets_with(3, 5),
            ),
        ],
    )
    health_db.write_log_events(
        app_conn,
        [
            health_db.LogEvent(
                DAY - timedelta(minutes=1),
                "trialwatch-worker",
                "ERROR",
                "trialwatch.worker",
                "unhandled error, reference abc123",
                "Traceback ...",
                None,
            ),
        ],
    )
    admin = signed_in_client(app_conn, "admin")
    page = admin.get("/admin/health")
    assert page.status_code == 200
    assert "/trials/{trial_id}" in page.text and "unhandled error, reference abc123" in page.text
    assert "50 ms" in page.text  # the 95th percentile: at most the 0.05 s bucket's bound
    assert admin.get("/admin/health?window=1h&level=WARNING").status_code == 200
    assert "unhandled error" not in admin.get("/admin/health?level=WARNING").text
    assert signed_in_client(app_conn, "moderator").get("/admin/health").status_code == 403


def test_the_worker_forgets_old_numbers_and_log_lines(conn):
    health_db.write_points(
        conn,
        [point("test.old", NOW - timedelta(days=91), {}, 1.0), point("test.old", NOW - timedelta(days=1), {}, 1.0)],
    )
    health_db.write_log_events(
        conn,
        [
            health_db.LogEvent(NOW - timedelta(days=31), "trialwatch-web", "WARNING", "x", "old", None, None),
        ],
    )
    points, log_events = health_db.forget(conn, timedelta(days=90), timedelta(days=30))
    assert points >= 1 and log_events >= 1
    assert health_db.totals(conn, "test.old", NOW - timedelta(days=365), "") == [health_db.Total("", 1.0, 0)]


def test_an_alert_that_could_not_be_sent_is_sent_at_the_next_look(app_conn, monkeypatch):
    attempts = []

    def send(email, url, recipients, sender):
        attempts.append(email)
        if len(attempts) == 1:
            raise OSError("mail server down")

    monkeypatch.setattr(alerts, "send", send)
    monkeypatch.setenv("TRIALWATCH_ALERT_EMAIL", "admin@test.example")
    monkeypatch.setenv("TRIALWATCH_SMTP_URL", "smtps://alerts%40test.example:secret@mail.test.example")
    health_db.write_points(
        app_conn,
        [
            point(
                "trialwatch.http.duration",
                NOW - timedelta(minutes=1),
                {"route": "/", "status_class": "5xx"},
                1.0,
                5,
                buckets_with(0, 5),
            ),
        ],
    )
    watch = alerts.Watch()
    alerts.look(app_conn, watch, NOW, "")
    alerts.look(app_conn, watch, NOW, "")
    alerts.look(app_conn, watch, NOW, "")
    assert len(attempts) == 2


def test_alerts_need_a_sender():
    email = alerts.message([health.Check("spend", "Spend", False, "a lot", "/admin/spend")], "")
    try:
        alerts.send(email, "smtp://relay.test.example:25", ["admin@test.example"], None)
    except ValueError as exc:
        assert "TRIALWATCH_ALERT_FROM" in str(exc)
    else:
        raise AssertionError("sent without a sender")


def test_a_failing_check_never_stops_the_worker(monkeypatch, caplog):
    def fails(*args, **kwargs):
        raise ValueError("no adapter 'gone'")

    monkeypatch.setattr(alerts, "look", fails)
    worker.watch_health(alerts.Watch())
    assert "could not ask the health checks" in caplog.text


def test_a_log_line_with_wrong_arguments_does_not_raise_where_it_was_logged(monkeypatch):
    monkeypatch.setattr(logging, "raiseExceptions", False)
    log_events = telemetry.LogEventsWaiting("trialwatch-test")
    logger = logging.getLogger("trialwatch.test_health.bad_args")
    logger.addHandler(log_events)
    # pytest's own log capture raises on a line that can't be formatted: keep the line from reaching it
    monkeypatch.setattr(logger, "propagate", False)
    try:
        logger.warning("job %s lost %s", 1)
    finally:
        logger.removeHandler(log_events)
    assert len(log_events.waiting) == 0

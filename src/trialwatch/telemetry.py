"""What TrialWatch measures about itself, for admins: traces of what took how long, counters such as
model calls and their cost, how long requests and searches took, and its logs.

The code records through OpenTelemetry's API. A process keeps what it records only after setup(), in
two places, each optional: its own database (record_in_database: every minute, the counters and
histograms of that minute and its warnings and errors, for /admin/health and the worker's alerts;
trialwatch.health), and Grafana, when OTEL_EXPORTER_OTLP_ENDPOINT names where to send traces, metrics and
logs (compose.yaml's lgtm container). `trialwatch web` and `trialwatch worker` record in the database;
until setup() every recording here does nothing and costs next to nothing (the tests, the command
line). Logs are JSON lines on stderr either way (log_config), each with the trace it was written in.

Never record what someone searched for, or who, or a prompt's or answer's text: names, counts and
durations only (ADR-008). Every span is redacted before it leaves the process (RedactingExporter): no
query string, no visitor's address, and on /find no error message, only its type. Queries are traced
without their parameters.
"""

import re
import collections
import json
import logging
import os
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from opentelemetry import metrics, trace
from opentelemetry.metrics import CallbackOptions, Observation
from opentelemetry.sdk.metrics import Counter, Histogram, ObservableCounter, ObservableGauge, UpDownCounter
from opentelemetry.sdk.metrics.export import (
    AggregationTemporality,
    Gauge,
    HistogramDataPoint,
    MetricExporter,
    MetricExportResult,
    MetricsData,
)
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status

tracer = trace.get_tracer("trialwatch")
meter = metrics.get_meter("trialwatch")

# Buckets for durations in seconds: OpenTelemetry's default ones are for milliseconds. /admin/health reads
# its 95th percentile as the upper bound of the bucket it falls in.
SECONDS_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 1800, 7200)

# Model calls (trialwatch.llm), by model, operation (check, annotate) and outcome (ok, error)
llm_calls = meter.create_counter("trialwatch.llm.calls", unit="{call}", description="model calls")
llm_tokens = meter.create_counter(
    "trialwatch.llm.tokens",
    unit="{token}",
    description="tokens billed, by kind (input, output, cache_write, cache_read)",
)
llm_cost = meter.create_counter("trialwatch.llm.cost", unit="USD", description="what priced model calls cost")
llm_duration = meter.create_histogram(
    "trialwatch.llm.duration",
    unit="s",
    description="how long a model call took",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)
# Patient searches (/find), by outcome: hits, empty (nothing found), error
search_requests = meter.create_counter("trialwatch.search.requests", unit="{search}", description="patient searches")
search_duration = meter.create_histogram(
    "trialwatch.search.duration",
    unit="s",
    description="how long a search took",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)
# Trial records fetched from a source, by source and outcome: ok, not_found, error
source_fetches = meter.create_counter("trialwatch.source.fetches", unit="{fetch}", description="records fetched")
# Job attempts that ended, by kind and status (succeeded, partial, failed, queued again, held, cancelled)
jobs_finished = meter.create_counter("trialwatch.jobs.finished", unit="{attempt}", description="job attempts ended")
jobs_duration = meter.create_histogram(
    "trialwatch.jobs.duration",
    unit="s",
    description="how long a job attempt took",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)
# Requests the web server answered, by route (its pattern, such as /trials/{trial_id}: never the address
# itself, which can hold what someone searched for), method and status class (2xx ... 5xx)
http_duration = meter.create_histogram(
    "trialwatch.http.duration",
    unit="s",
    description="how long the web server took to answer a request",
    explicit_bucket_boundaries_advisory=SECONDS_BUCKETS,
)

ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
# Span attributes never exported: those that can hold a request's query string (what someone searched
# for), and the visitor's address (behind the proxy, their own), which with a search's span would say
# who searched when
PRIVATE_ATTRIBUTES = (
    "url.query",
    "url.full",
    "http.target",
    "http.url",
    "net.peer.ip",
    "net.peer.port",
    "client.address",
    "client.port",
    "http.client_ip",
    "net.sock.peer.addr",
    "net.sock.peer.port",
)
# Pages whose errors may quote what someone searched for: their error log line keeps only the error's
# type (web/app.py; every span keeps only an error's type anyway)
PRIVATE_PATHS = ("/find", "/api/recruiting")
# ... or what someone wrote about themselves in a report of incorrect data (feedback/routes.py)
PRIVATE_PATTERNS = (re.compile(r"/trials/[^/]+/report"), re.compile(r"/admin/reports(/.*)?"))
# Not traced: the health checks Docker and the proxy make every few seconds
UNTRACED_PATHS = "healthz,readyz"
# Libraries that log every request with its whole address (a query string included), and the
# development server's file watcher: warnings only. httpx2 is the client of Anthropic's SDK and the tests
QUIET_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2", "watchfiles")


def is_private(path: str) -> bool:
    """Whether an error on this page may quote what a visitor typed."""
    if path in PRIVATE_PATHS:
        return True
    return any(pattern.fullmatch(path) for pattern in PRIVATE_PATTERNS)


# --- the worker's heartbeat ------------------------------------------------------------------------

# The file the worker touches while it is alive, for compose's healthcheck to read its age
HEARTBEAT_FILE = Path(os.environ.get("TRIALWATCH_HEARTBEAT_FILE", "/tmp/trialwatch-worker.alive"))
_last_heartbeat: float | None = None


def heartbeat() -> None:
    """The worker is alive: its file's time and the trialwatch.worker.heartbeat gauge say when."""
    global _last_heartbeat
    _last_heartbeat = time.time()
    try:
        HEARTBEAT_FILE.touch()
    except OSError:  # a read-only place: the gauge still says it
        pass


def _heartbeat_observation(options: CallbackOptions) -> Iterable[Observation]:
    if _last_heartbeat is None:
        return []
    return [Observation(_last_heartbeat)]


meter.create_observable_gauge(
    "trialwatch.worker.heartbeat",
    callbacks=[_heartbeat_observation],
    unit="s",
    description="when the worker last said it is alive (Unix time)",
)


# --- logs ----------------------------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per line: time, level, logger, message, the trace and span it was written in,
    and an exception's traceback when one was logged."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            entry["trace_id"] = format(span.trace_id, "032x")
            entry["span_id"] = format(span.span_id, "016x")
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def log_config() -> dict:
    """Logging for the web server and the worker: JSON lines on stderr from INFO up, uvicorn's too, its
    access log without query strings (web/privacy.py)."""
    config = {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "strip_query": {"()": "trialwatch.web.privacy.StripQueryFilter"},
            "error_type_only": {"()": "trialwatch.web.privacy.ErrorTypeOnlyFilter"},
        },
        "formatters": {"json": {"()": "trialwatch.telemetry.JsonFormatter"}},
        "handlers": {"stderr": {"class": "logging.StreamHandler", "formatter": "json", "stream": "ext://sys.stderr"}},
        "loggers": {
            "uvicorn": {"handlers": ["stderr"], "level": "INFO", "propagate": False},
            # uvicorn logs an unhandled error again after our error page did (web/app.py): by its type and
            # where it was raised, as ours does on /find, since its message may quote a search
            "uvicorn.error": {"level": "INFO", "filters": ["error_type_only"]},
            # on the logger, so every handler gets the line without its query string, OpenTelemetry's too
            "uvicorn.access": {"handlers": ["stderr"], "level": "INFO", "propagate": False, "filters": ["strip_query"]},
        },
        "root": {"handlers": ["stderr"], "level": "INFO"},
    }
    for name in QUIET_LOGGERS:
        config["loggers"][name] = {"level": "WARNING"}
    return config


# --- redaction -----------------------------------------------------------------------------------


def _error_type_only(event: Event) -> Event:
    """An exception event with its type only: its message and traceback may quote a search."""
    kept = {}
    for name, value in event.attributes.items():
        if name == "exception.type":
            kept[name] = value
    return Event(event.name, kept, event.timestamp)


def _status_type_only(status: Status) -> Status:
    """An error status with the error's type only: the SDK writes "Type: message" into it."""
    if status.description is None:
        return status
    error_type = status.description.split(":", 1)[0]
    return Status(status.status_code, error_type)


def redacted(span: ReadableSpan) -> ReadableSpan:
    """A copy of a finished span without what may say what someone searched for or who they are: query
    strings and visitors' addresses, and an error's message and traceback (in its events and its
    status). On every span, not only /find's: a span inside a search (search.find, its queries) does not
    carry the page's path, and its errors may quote the search as well."""
    attributes = {}
    for name, value in span.attributes.items():
        if name not in PRIVATE_ATTRIBUTES:
            attributes[name] = value
    events = []
    for event in span.events:
        if event.name == "exception":
            events.append(_error_type_only(event))
        else:
            events.append(event)
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=attributes,
        events=events,
        links=span.links,
        kind=span.kind,
        status=_status_type_only(span.status),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingExporter(SpanExporter):
    """Sends spans on to another exporter, each redacted first."""

    def __init__(self, inner: SpanExporter) -> None:
        self.inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        cleaned = []
        for span in spans:
            cleaned.append(redacted(span))
        return self.inner.export(cleaned)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


# --- recording it in TrialWatch's own database ------------------------------------------------------

# How often each process writes what it counted (the minute's numbers), and how many warnings and errors
# it keeps waiting for that at most: a flood (a database gone for a while) drops the oldest
RECORD_EVERY_MS = 60_000
LOG_EVENTS_WAITING = 1000
LONGEST_LOGGED_TEXT = 8000


def _text_cut(text: str) -> str:
    if len(text) <= LONGEST_LOGGED_TEXT:
        return text
    return text[:LONGEST_LOGGED_TEXT] + " …"


class LogEventsWaiting(logging.Handler):
    """Keeps each warning and error logged in this process until the next minute's write (DatabaseExporter):
    writing each at once would need a connection for every line, and a line about the database failing
    would try the database again."""

    def __init__(self, service: str) -> None:
        super().__init__(level=logging.WARNING)
        self.service = service
        self.waiting = collections.deque(maxlen=LOG_EVENTS_WAITING)
        self.setFormatter(logging.Formatter())

    def emit(self, record: logging.LogRecord) -> None:
        # like logging's own handlers: a line that can't be formatted (wrong arguments) never raises into
        # the code that logged it
        try:
            self.waiting.append(self.event_of(record))
        except Exception:
            self.handleError(record)

    def event_of(self, record: logging.LogRecord):
        from trialwatch.db import health as health_db

        exception = None
        if record.exc_info:
            exception = _text_cut(self.formatter.formatException(record.exc_info))
        trace_id = None
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            trace_id = format(span.trace_id, "032x")
        event = health_db.LogEvent(
            at=datetime.fromtimestamp(record.created, UTC),
            service=self.service,
            level=record.levelname,
            logger=record.name,
            message=_text_cut(record.getMessage()),
            exception=exception,
            trace_id=trace_id,
        )
        return event

    def take(self) -> list:
        """The lines waiting, oldest first; they no longer wait."""
        taken = []
        while self.waiting:
            taken.append(self.waiting.popleft())
        return taken


def _attributes(point) -> dict:
    attributes = {}
    for name, value in point.attributes.items():
        attributes[name] = str(value)
    return attributes


def points_of(metrics_data: MetricsData, service: str) -> list:
    """One minute's numbers as rows of core.metric_point (db/health.py): every data point of every
    metric, counters and histograms as what they counted since the last time (delta temporality)."""
    from trialwatch.db import health as health_db

    points = []
    for resource_metrics in metrics_data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                for point in metric.data.data_points:
                    at = datetime.fromtimestamp(point.time_unix_nano / 1e9, UTC)
                    attributes = _attributes(point)
                    if isinstance(point, HistogramDataPoint):
                        if point.count == 0:
                            continue
                        row = health_db.Point(
                            at=at,
                            service=service,
                            name=metric.name,
                            attributes=attributes,
                            value=float(point.sum),
                            count=point.count,
                            bounds=list(point.explicit_bounds),
                            buckets=list(point.bucket_counts),
                        )
                    else:
                        # a counter that counted nothing this minute says nothing; a gauge always does
                        if point.value == 0 and not isinstance(metric.data, Gauge):
                            continue
                        row = health_db.Point(
                            at=at, service=service, name=metric.name, attributes=attributes, value=float(point.value)
                        )
                    points.append(row)
    return points


# Counters and histograms as what they counted since the last write, so each row is one minute's numbers
# and a restart loses nothing but the minute it was in
DELTA = {
    Counter: AggregationTemporality.DELTA,
    UpDownCounter: AggregationTemporality.CUMULATIVE,
    Histogram: AggregationTemporality.DELTA,
    ObservableCounter: AggregationTemporality.DELTA,
    ObservableGauge: AggregationTemporality.CUMULATIVE,
}


class DatabaseExporter(MetricExporter):
    """Every minute: writes what the process counted that minute (core.metric_point) and the warnings and
    errors it logged (core.log_event). When the database can't take them, that minute's numbers are lost
    and the log lines wait for the next try (a few at most); the process goes on either way."""

    def __init__(self, service: str, log_events: LogEventsWaiting) -> None:
        super().__init__(preferred_temporality=DELTA)
        self.service = service
        self.log_events = log_events

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs) -> MetricExportResult:
        from trialwatch import db
        from trialwatch.db import health as health_db

        points = points_of(metrics_data, self.service)
        events = self.log_events.take()
        try:
            with db.connect_system() as conn:
                with conn.transaction():
                    health_db.write_points(conn, points)
                    health_db.write_log_events(conn, events)
        except psycopg.Error as exc:
            for event in events:
                self.log_events.waiting.append(event)
            # not logged as a warning: it would wait in log_events for the same database
            logging.getLogger("trialwatch.telemetry").info("could not record this minute's numbers (%s)", exc)
            return MetricExportResult.FAILURE
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return True

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        return None


# --- sending it to Grafana -----------------------------------------------------------------------

_set_up = False
_meter_provider = None
# Set by `trialwatch web` for the app uvicorn imports: record in the database (the tests import it without)
RECORD_IN_DATABASE = "TRIALWATCH_RECORD_IN_DATABASE"


def recording_in_database() -> bool:
    return os.environ.get(RECORD_IN_DATABASE) == "1"


def exporting() -> bool:
    return bool(os.environ.get(ENDPOINT))


def setup(
    service: str, span_exporter=None, metric_reader=None, log_exporter=None, record_in_database: bool = False
) -> bool:
    """Once per process: record what it measures. With record_in_database, every minute into its own
    database (DatabaseExporter). When OTEL_EXPORTER_OTLP_ENDPOINT is set, also send traces, metrics and
    logs there (OTLP over HTTP), each span redacted first, and trace database queries (without their
    parameters) and outgoing HTTP calls. The tests give in-memory exporters instead. With none of these,
    nothing is set up. Returns whether it is set up."""
    global _set_up
    if _set_up:
        return True
    to_grafana = span_exporter is not None or exporting()
    if not to_grafana and not record_in_database:
        return False
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    resource = Resource.create({"service.name": service, "service.namespace": "trialwatch"})
    readers = []
    if record_in_database:
        log_events = LogEventsWaiting(service)
        logging.getLogger().addHandler(log_events)
        # uvicorn's own lines don't reach the root logger
        logging.getLogger("uvicorn").addHandler(log_events)
        exporter = DatabaseExporter(service, log_events)
        readers.append(PeriodicExportingMetricReader(exporter, export_interval_millis=RECORD_EVERY_MS))
    if to_grafana:
        if metric_reader is None:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

            metric_reader = PeriodicExportingMetricReader(OTLPMetricExporter())
        readers.append(metric_reader)
        _send_traces_and_logs(resource, span_exporter, log_exporter)
    global _meter_provider
    _meter_provider = MeterProvider(resource=resource, metric_readers=readers)
    metrics.set_meter_provider(_meter_provider)
    _set_up = True
    return True


def flush() -> None:
    """Write now what the process recorded since the last minute (before it ends itself with os._exit)."""
    if _meter_provider is not None:
        _meter_provider.force_flush(timeout_millis=10_000)


def _send_traces_and_logs(resource, span_exporter, log_exporter) -> None:
    """Traces and logs to Grafana (or the tests' exporters), and the instrumentation that makes them."""
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    tracer_provider = TracerProvider(resource=resource)
    if span_exporter is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        tracer_provider.add_span_processor(BatchSpanProcessor(RedactingExporter(OTLPSpanExporter())))
    else:
        tracer_provider.add_span_processor(SimpleSpanProcessor(RedactingExporter(span_exporter)))
    trace.set_tracer_provider(tracer_provider)

    logger_provider = LoggerProvider(resource=resource)
    if log_exporter is None:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

        logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    else:
        logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
    handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger().addHandler(handler)
    # uvicorn's access log doesn't reach the root logger; its lines are already without query strings
    logging.getLogger("uvicorn.access").addHandler(handler)

    PsycopgInstrumentor().instrument(enable_commenter=False, capture_parameters=False)
    HTTPXClientInstrumentor().instrument()


def instrument_app(app) -> None:
    """Trace the web app's requests (not the health checks), when traces are sent to Grafana."""
    if not _set_up or not isinstance(trace.get_tracer_provider(), _sdk_tracer_provider()):
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls=UNTRACED_PATHS)


def _sdk_tracer_provider() -> type:
    from opentelemetry.sdk.trace import TracerProvider

    return TracerProvider


def trace_id() -> str | None:
    """The trace the code runs in now, as Grafana names it; None when nothing is traced."""
    span = trace.get_current_span().get_span_context()
    if not span.is_valid:
        return None
    return format(span.trace_id, "032x")

-- migrate:up

-- What TrialWatch records about itself in its own database, for the admins' health page (/admin/health)
-- and the worker's alerts, so a server without Grafana (Coolify) still has them (telemetry.py,
-- db/health.py). Each process writes every minute what its counters and histograms counted in that minute,
-- and its warnings and errors. Kept for a while only: the worker forgets metric points after 90 days and
-- log lines after 30. Not audited: written every minute by TrialWatch itself, never by a person.
SET LOCAL trialwatch.actor = '1';

-- One minute's value of one metric for one set of attributes (route and status, outcome, model ...).
-- A counter: what it counted that minute, in value. A histogram: how many in count, their sum in value, and
-- how many fell in each bucket (buckets[i] counts those up to bounds[i]; the last, those above every bound).
-- A gauge: its value at the minute's end.
CREATE TABLE core.metric_point (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at         timestamptz NOT NULL,
    service    text NOT NULL,
    name       text NOT NULL,
    attributes jsonb NOT NULL DEFAULT '{}',
    value      double precision NOT NULL,
    count      bigint,
    bounds     double precision[],
    buckets    bigint[]
);
CREATE INDEX metric_point_name_at_idx ON core.metric_point (name, at);
-- when each process last wrote (/admin/health)
CREATE INDEX metric_point_service_at_idx ON core.metric_point (service, at);
COMMENT ON TABLE core.metric_point IS 'each minute''s counters, histograms and gauges of the web server and '
    'the worker (telemetry.py), for /admin/health; kept 90 days';

-- A warning or an error a process logged. Its message is what went to the log (already without what someone
-- searched for: telemetry.py, web/privacy.py); exception holds its traceback, if one was logged.
CREATE TABLE core.log_event (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at        timestamptz NOT NULL,
    service   text NOT NULL,
    level     text NOT NULL,
    logger    text NOT NULL,
    message   text NOT NULL,
    exception text,
    trace_id  text
);
CREATE INDEX log_event_at_idx ON core.log_event (at);
COMMENT ON TABLE core.log_event IS 'warnings and errors of the web server and the worker, for /admin/health; '
    'kept 30 days';

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DROP TABLE core.log_event;
DROP TABLE core.metric_point;

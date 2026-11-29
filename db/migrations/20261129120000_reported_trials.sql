-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- What the public reports count (web/reports.py), kept instead of worked out for each page view: every report
-- page grouped every checked trial's current judgement, locations and sponsors again, and the sponsors report
-- did it once more per sponsor (it never opened in production, 2026-11). The counts only change when a run
-- finishes, a judgement is withdrawn, a source refresh changes a trial's sponsors or places, or trials or
-- organisations are merged; db/reports.refresh works them out again then (jobs/worker.py).

-- Nothing they count changes between their first working out below and the triggers that note changes
LOCK TABLE checks.run, checks.judgement, core.trial, core.trial_location, core.trial_sponsor, core.organisation
    IN SHARE ROW EXCLUSIVE MODE;

-- Each checked trial's current published result under each requirement set: not merged, not withdrawn
CREATE MATERIALIZED VIEW checks.reported_trial AS
SELECT jc.trial_id, jc.requirements, jc.label
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_key ON checks.reported_trial (trial_id, requirements);
CREATE INDEX reported_trial_requirements_idx ON checks.reported_trial (requirements);

-- ... once per country it runs in (a country counts once whatever the case of its name: `key`)
CREATE MATERIALIZED VIEW checks.reported_trial_country AS
SELECT jc.trial_id, jc.requirements, jc.label, lower(l.country) AS key, min(l.country) AS country
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
  JOIN core.trial_location l ON l.trial_id = t.id
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL
 GROUP BY jc.trial_id, jc.requirements, jc.label, lower(l.country);
CREATE UNIQUE INDEX reported_trial_country_key ON checks.reported_trial_country (trial_id, requirements, key);
CREATE INDEX reported_trial_country_idx ON checks.reported_trial_country (requirements, key);

-- ... once per primary sponsor (not removed, not merged into another)
CREATE MATERIALIZED VIEW checks.reported_trial_sponsor AS
SELECT jc.trial_id, jc.requirements, jc.label, s.organisation_id
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
  JOIN core.trial_sponsor s ON s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL
  JOIN core.organisation o ON o.id = s.organisation_id AND o.merged_into IS NULL
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_sponsor_key ON checks.reported_trial_sponsor (trial_id, requirements, organisation_id);
CREATE INDEX reported_trial_sponsor_idx ON checks.reported_trial_sponsor (requirements, organisation_id);

-- That something they count changed since they were last worked out: a row per statement that changed it,
-- added by triggers (an insert never waits on another session, as an update of one shared row would) and
-- taken away by the refresh that saw it
CREATE TABLE checks.report_change (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    on_table text NOT NULL,
    -- the transaction that noted it: one row per transaction is enough (a source transfer writes a trial's
    -- places in a statement each, for every trial)
    xact xid8 NOT NULL DEFAULT pg_current_xact_id()
);
CREATE INDEX report_change_xact_idx ON checks.report_change (xact);
COMMENT ON TABLE checks.report_change IS 'changes the kept report counts have not been worked out again for yet';

-- When they were last worked out, and how long it took (one row)
CREATE TABLE checks.report_refresh (
    one boolean PRIMARY KEY DEFAULT true CHECK (one),
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    took_ms integer NOT NULL DEFAULT 0
);
INSERT INTO checks.report_refresh DEFAULT VALUES;

CREATE FUNCTION checks.note_report_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO checks.report_change (on_table)
    SELECT TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME
     WHERE NOT EXISTS (SELECT FROM checks.report_change WHERE xact = pg_current_xact_id());
    RETURN NULL;
END $$;
-- a run's judgements count once it finishes; a judgement's result, error or withdrawal changes what counts
CREATE TRIGGER report_change AFTER UPDATE OF finished_at ON checks.run
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE OF label, error, withdrawn_at ON checks.judgement
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE OF merged_into ON core.trial
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE ON core.trial_location
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE ON core.trial_sponsor
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE OF merged_into ON core.organisation
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DROP TRIGGER report_change ON core.organisation;
DROP TRIGGER report_change ON core.trial_sponsor;
DROP TRIGGER report_change ON core.trial_location;
DROP TRIGGER report_change ON core.trial;
DROP TRIGGER report_change ON checks.judgement;
DROP TRIGGER report_change ON checks.run;
DROP FUNCTION checks.note_report_change();
DROP TABLE checks.report_refresh;
DROP TABLE checks.report_change;
DROP MATERIALIZED VIEW checks.reported_trial_sponsor;
DROP MATERIALIZED VIEW checks.reported_trial_country;
DROP MATERIALIZED VIEW checks.reported_trial;

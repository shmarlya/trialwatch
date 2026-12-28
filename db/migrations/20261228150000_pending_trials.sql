-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- An admin sets a trial to pending while something about it is looked into (ADR-013): the public sees nothing
-- of it until an admin shows it again. No job changes this.
ALTER TABLE core.trial
    ADD COLUMN pending_at timestamptz,
    ADD COLUMN pending_by bigint REFERENCES core.actor (id),
    ADD COLUMN pending_note text,
    ADD CONSTRAINT trial_pending_check
        CHECK ((pending_at IS NULL) = (pending_by IS NULL) AND (pending_note IS NULL OR pending_at IS NOT NULL));
COMMENT ON COLUMN core.trial.pending_at IS 'since when an admin hides the trial from the public; NULL: it is shown';
COMMENT ON COLUMN core.trial.pending_note IS 'why, for staff only';

-- The reports leave pending trials out, and are worked out again when one is hidden or shown
DROP MATERIALIZED VIEW checks.reported_trial;
DROP MATERIALIZED VIEW checks.reported_trial_country;
DROP MATERIALIZED VIEW checks.reported_trial_sponsor;

CREATE MATERIALIZED VIEW checks.reported_trial AS
SELECT jc.trial_id, jc.requirements, jc.label, checks.items_reported(jc.parts) AS items_reported
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
 WHERE t.merged_into IS NULL AND t.pending_at IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_key ON checks.reported_trial (trial_id, requirements);
CREATE INDEX reported_trial_requirements_idx ON checks.reported_trial (requirements);

CREATE MATERIALIZED VIEW checks.reported_trial_country AS
SELECT rt.trial_id, rt.requirements, rt.label, rt.items_reported, lower(l.country) AS key, min(l.country) AS country
  FROM (SELECT jc.trial_id, jc.requirements, jc.label, checks.items_reported(jc.parts) AS items_reported
          FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
         WHERE t.merged_into IS NULL AND t.pending_at IS NULL AND jc.withdrawn_at IS NULL) rt
  JOIN core.trial_location l ON l.trial_id = rt.trial_id
 GROUP BY rt.trial_id, rt.requirements, rt.label, rt.items_reported, lower(l.country);
CREATE UNIQUE INDEX reported_trial_country_key ON checks.reported_trial_country (trial_id, requirements, key);
CREATE INDEX reported_trial_country_idx ON checks.reported_trial_country (requirements, key);

CREATE MATERIALIZED VIEW checks.reported_trial_sponsor AS
SELECT jc.trial_id, jc.requirements, jc.label, checks.items_reported(jc.parts) AS items_reported, s.organisation_id
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
  JOIN core.trial_sponsor s ON s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL
  JOIN core.organisation o ON o.id = s.organisation_id AND o.merged_into IS NULL
 WHERE t.merged_into IS NULL AND t.pending_at IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_sponsor_key ON checks.reported_trial_sponsor (trial_id, requirements, organisation_id);
CREATE INDEX reported_trial_sponsor_idx ON checks.reported_trial_sponsor (requirements, organisation_id);

DROP TRIGGER report_change ON core.trial;
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE OF merged_into, pending_at ON core.trial
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DROP MATERIALIZED VIEW checks.reported_trial;
DROP MATERIALIZED VIEW checks.reported_trial_country;
DROP MATERIALIZED VIEW checks.reported_trial_sponsor;

DROP TRIGGER report_change ON core.trial;
CREATE TRIGGER report_change AFTER INSERT OR DELETE OR UPDATE OF merged_into ON core.trial
    FOR EACH STATEMENT EXECUTE FUNCTION checks.note_report_change();

ALTER TABLE core.trial DROP CONSTRAINT trial_pending_check, DROP COLUMN pending_at, DROP COLUMN pending_by,
    DROP COLUMN pending_note;

CREATE MATERIALIZED VIEW checks.reported_trial AS
SELECT jc.trial_id, jc.requirements, jc.label, checks.items_reported(jc.parts) AS items_reported
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_key ON checks.reported_trial (trial_id, requirements);
CREATE INDEX reported_trial_requirements_idx ON checks.reported_trial (requirements);

CREATE MATERIALIZED VIEW checks.reported_trial_country AS
SELECT rt.trial_id, rt.requirements, rt.label, rt.items_reported, lower(l.country) AS key, min(l.country) AS country
  FROM (SELECT jc.trial_id, jc.requirements, jc.label, checks.items_reported(jc.parts) AS items_reported
          FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
         WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL) rt
  JOIN core.trial_location l ON l.trial_id = rt.trial_id
 GROUP BY rt.trial_id, rt.requirements, rt.label, rt.items_reported, lower(l.country);
CREATE UNIQUE INDEX reported_trial_country_key ON checks.reported_trial_country (trial_id, requirements, key);
CREATE INDEX reported_trial_country_idx ON checks.reported_trial_country (requirements, key);

CREATE MATERIALIZED VIEW checks.reported_trial_sponsor AS
SELECT jc.trial_id, jc.requirements, jc.label, checks.items_reported(jc.parts) AS items_reported, s.organisation_id
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
  JOIN core.trial_sponsor s ON s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL
  JOIN core.organisation o ON o.id = s.organisation_id AND o.merged_into IS NULL
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_sponsor_key ON checks.reported_trial_sponsor (trial_id, requirements, organisation_id);
CREATE INDEX reported_trial_sponsor_idx ON checks.reported_trial_sponsor (requirements, organisation_id);

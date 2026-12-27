-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- The share of a trial's items its results summary reports, 0 to 100 (ADR-011): of the items with a decided
-- answer, those reported in full. Undecided items and those that don't apply are left out; null when none is
-- decided. The answers: checks/requirements.py ITEM_ANSWERS.
CREATE FUNCTION checks.items_reported(parts jsonb) RETURNS real LANGUAGE sql IMMUTABLE AS $$
    SELECT (100.0 * count(*) FILTER (WHERE part.answer = 'reported')
            / nullif(count(*) FILTER (WHERE part.answer IN ('reported', 'partly reported', 'missing')), 0))::real
      FROM jsonb_each_text(parts) AS part(code, answer)
$$;

-- What the public reports count (migration 20261129120000), now with each trial's share
DROP MATERIALIZED VIEW checks.reported_trial;
DROP MATERIALIZED VIEW checks.reported_trial_country;
DROP MATERIALIZED VIEW checks.reported_trial_sponsor;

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

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DROP MATERIALIZED VIEW checks.reported_trial_sponsor;
DROP MATERIALIZED VIEW checks.reported_trial_country;
DROP MATERIALIZED VIEW checks.reported_trial;
DROP FUNCTION checks.items_reported(jsonb);

CREATE MATERIALIZED VIEW checks.reported_trial AS
SELECT jc.trial_id, jc.requirements, jc.label
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_key ON checks.reported_trial (trial_id, requirements);
CREATE INDEX reported_trial_requirements_idx ON checks.reported_trial (requirements);

CREATE MATERIALIZED VIEW checks.reported_trial_country AS
SELECT jc.trial_id, jc.requirements, jc.label, lower(l.country) AS key, min(l.country) AS country
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
  JOIN core.trial_location l ON l.trial_id = t.id
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL
 GROUP BY jc.trial_id, jc.requirements, jc.label, lower(l.country);
CREATE UNIQUE INDEX reported_trial_country_key ON checks.reported_trial_country (trial_id, requirements, key);
CREATE INDEX reported_trial_country_idx ON checks.reported_trial_country (requirements, key);

CREATE MATERIALIZED VIEW checks.reported_trial_sponsor AS
SELECT jc.trial_id, jc.requirements, jc.label, s.organisation_id
  FROM core.trial t JOIN checks.judgement_current jc ON jc.trial_id = t.id
  JOIN core.trial_sponsor s ON s.trial_id = t.id AND s.is_primary AND s.removed_at IS NULL
  JOIN core.organisation o ON o.id = s.organisation_id AND o.merged_into IS NULL
 WHERE t.merged_into IS NULL AND jc.withdrawn_at IS NULL;
CREATE UNIQUE INDEX reported_trial_sponsor_key ON checks.reported_trial_sponsor (trial_id, requirements, organisation_id);
CREATE INDEX reported_trial_sponsor_idx ON checks.reported_trial_sponsor (requirements, organisation_id);

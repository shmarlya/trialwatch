-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- "Does this trial run in this country?" (overview._PUBLISHED_TRIALS, the country reports' trial lists): with
-- only an index on the trial and one on the country, Postgres crossed the trial's sites with every site in a
-- big country, once per trial (0.25 s for the United States in production's data, 2026-11)
CREATE INDEX trial_location_trial_country_idx ON core.trial_location (trial_id, lower(country));

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DROP INDEX core.trial_location_trial_country_idx;

-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- A job of kind reference loads GeoNames and MeSH when they are missing (jobs/reference.py): the worker queues
-- one when it starts, so a database where nobody ran `geo load` and `vocab load` (production, 2026-11) gets
-- them. Never on a schedule: a schedule's kinds stay as they are.
ALTER TABLE jobs.job DROP CONSTRAINT job_kind_check;
ALTER TABLE jobs.job ADD CONSTRAINT job_kind_check
    CHECK (kind IN ('sync', 'transfer', 'check', 'refresh', 'annotate', 'reference'));

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DELETE FROM jobs.job_line WHERE job_id IN (SELECT id FROM jobs.job WHERE kind = 'reference');
DELETE FROM jobs.job WHERE kind = 'reference';
ALTER TABLE jobs.job DROP CONSTRAINT job_kind_check;
ALTER TABLE jobs.job ADD CONSTRAINT job_kind_check
    CHECK (kind IN ('sync', 'transfer', 'check', 'refresh', 'annotate'));

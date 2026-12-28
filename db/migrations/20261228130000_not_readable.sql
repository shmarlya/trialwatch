-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- No case waits for a person any more (ADR-012). A trial whose results documents can't be read, or that the
-- model refuses, gets a judgement all the same: every item counts as not reported, and `unread` says why.
ALTER TABLE checks.judgement
    ADD COLUMN unread text,
    ADD CONSTRAINT judgement_unread_check CHECK (unread IS NULL OR error IS NULL);
COMMENT ON COLUMN checks.judgement.unread IS
    'why the trial could not be read, for the public: all its items then count as not reported; NULL: it was read';

-- A file whose bytes can't be read (cut short at the source, not a PDF) no longer keeps its trial from being
-- checked: the check reads the trial's other documents.
ALTER TABLE core.file ADD COLUMN unreadable text;
COMMENT ON COLUMN core.file.unreadable IS
    'why its page text can''t be read, as found by the last try; NULL: it was read, or not tried yet';

-- Nothing is left out as stuck: the refresh takes every trial its source lists (ADR-010)
DROP VIEW core.evidence_status;
CREATE VIEW core.evidence_status AS
 SELECT ts.source_id,
    ts.source_key,
    ts.trial_id,
    (l.source_key IS NOT NULL) AS listed,
    l.delisted_at,
    l.title,
    l.source_updated_on,
    l.summary,
        CASE
            WHEN (e.status IS NULL) THEN 'not transferred'::text
            WHEN (e.status = 'failed'::text) THEN 'failed'::text
            WHEN (l.source_updated_on >= ((e.transferred_at AT TIME ZONE 'UTC'::text))::date) THEN 'stale'::text
            ELSE 'complete'::text
        END AS status,
    e.transferred_at,
    e.ingest_run_id,
    e.document_kinds,
    e.documents,
    e.pages,
    e.errors,
    l.recruiting,
    COALESCE(e.failures, 0) AS failures
   FROM ((core.trial_source ts
     LEFT JOIN core.source_listing l USING (source_id, source_key))
     LEFT JOIN core.evidence_transfer e USING (source_id, source_key));

-- migrate:down
SET LOCAL trialwatch.actor = '1';

CREATE OR REPLACE VIEW core.evidence_status AS
 SELECT ts.source_id,
    ts.source_key,
    ts.trial_id,
    (l.source_key IS NOT NULL) AS listed,
    l.delisted_at,
    l.title,
    l.source_updated_on,
    l.summary,
        CASE
            WHEN (e.status IS NULL) THEN 'not transferred'::text
            WHEN (e.status = 'failed'::text) THEN 'failed'::text
            WHEN (l.source_updated_on >= ((e.transferred_at AT TIME ZONE 'UTC'::text))::date) THEN 'stale'::text
            ELSE 'complete'::text
        END AS status,
    e.transferred_at,
    e.ingest_run_id,
    e.document_kinds,
    e.documents,
    e.pages,
    e.errors,
    l.recruiting,
    COALESCE(e.failures, 0) AS failures,
    COALESCE(e.status = 'failed'::text AND e.failures >= 3
        AND NOT COALESCE(l.source_updated_on >= e.failed_on, false), false) AS stuck
   FROM ((core.trial_source ts
     LEFT JOIN core.source_listing l USING (source_id, source_key))
     LEFT JOIN core.evidence_transfer e USING (source_id, source_key));

ALTER TABLE core.file DROP COLUMN unreadable;
ALTER TABLE checks.judgement DROP CONSTRAINT judgement_unread_check, DROP COLUMN unread;

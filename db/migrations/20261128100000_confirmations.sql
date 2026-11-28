-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- A request the model was already asked, exactly, is answered from its recorded call (llm.RecordedAnswers):
-- found by its custom id (the sha256 of what was sent), which direct calls now get too
CREATE INDEX llm_call_custom_id_idx ON core.llm_call (custom_id, operation, id DESC) WHERE error IS NULL;

-- A check run that judged a trial exactly as its current judgement (the same label, parts, record, document
-- versions and answers, with no new model call) confirms that judgement instead of adding the same one again:
-- the judgement is then current as of the confirming run (checks.judgement_current.checked_at)
CREATE TABLE checks.confirmation (
    run_id bigint NOT NULL REFERENCES checks.run (id),
    trial_id bigint NOT NULL,
    judgement_run_id bigint NOT NULL,
    at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, trial_id),
    FOREIGN KEY (judgement_run_id, trial_id) REFERENCES checks.judgement (run_id, trial_id),
    CHECK (judgement_run_id < run_id)
);
CREATE INDEX confirmation_judgement_idx ON checks.confirmation (trial_id, judgement_run_id, run_id DESC);

-- checked_at: when the judgement was last made or confirmed (its run's start, or the newest ended run that
-- confirmed it); what changed after that makes it outdated. confirmed_by: that run, if any.
CREATE OR REPLACE VIEW checks.judgement_current AS
SELECT DISTINCT ON (j.trial_id, r.requirements)
       j.run_id, j.trial_id, j.label, j.parts, j.trial_record_id, j.document_versions, j.served_by, j.duration_ms,
       r.model, r.prompt, r.requirements, r.started_at,
       (EXISTS (SELECT FROM core.document_version v
                JOIN core.trial_document l ON l.document_id = v.document_id AND l.trial_id = j.trial_id
                WHERE v.id = ANY (j.document_versions) AND (v.replaced_at IS NOT NULL OR l.removed_at IS NOT NULL))
        OR EXISTS (SELECT FROM core.trial_document l JOIN core.document_current d ON d.id = l.document_id
                   WHERE l.trial_id = j.trial_id AND l.removed_at IS NULL
                     AND NOT (d.version_id = ANY (j.document_versions))
                     AND d.kind IN (SELECT jsonb_array_elements_text(r.requirements_text::jsonb -> 'document_kinds')))
        OR EXISTS (SELECT FROM core.trial_record_current c
                   WHERE c.trial_id = j.trial_id AND c.id IS DISTINCT FROM j.trial_record_id
                     AND c.fetched_at > coalesce(k.started_at, r.started_at))
        -- OCR read a picture's text in one of its files after the check began: it read less than there is
        OR EXISTS (SELECT FROM core.document_version v JOIN core.page_ocr o ON o.file_sha256 = v.file_sha256
                   WHERE v.id = ANY (j.document_versions) AND o.text IS NOT NULL
                     AND o.created_at > coalesce(k.started_at, r.started_at))) AS outdated,
       r.finished_at AS published_at, j.agreement, j.withdrawn_at, j.withdrawn_reason,
       coalesce(k.started_at, r.started_at) AS checked_at, k.run_id AS confirmed_by
FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
LEFT JOIN LATERAL (SELECT c.run_id, cr.started_at
                     FROM checks.confirmation c JOIN checks.run cr ON cr.id = c.run_id
                    WHERE c.trial_id = j.trial_id AND c.judgement_run_id = j.run_id AND cr.finished_at IS NOT NULL
                    ORDER BY c.run_id DESC LIMIT 1) k ON true
WHERE j.error IS NULL AND r.finished_at IS NOT NULL
ORDER BY j.trial_id, r.requirements, j.run_id DESC;

-- migrate:down
SET LOCAL trialwatch.actor = '1';

DROP VIEW checks.judgement_current;
CREATE VIEW checks.judgement_current AS
SELECT DISTINCT ON (j.trial_id, r.requirements)
       j.run_id, j.trial_id, j.label, j.parts, j.trial_record_id, j.document_versions, j.served_by, j.duration_ms,
       r.model, r.prompt, r.requirements, r.started_at,
       (EXISTS (SELECT FROM core.document_version v
                JOIN core.trial_document l ON l.document_id = v.document_id AND l.trial_id = j.trial_id
                WHERE v.id = ANY (j.document_versions) AND (v.replaced_at IS NOT NULL OR l.removed_at IS NOT NULL))
        OR EXISTS (SELECT FROM core.trial_document l JOIN core.document_current d ON d.id = l.document_id
                   WHERE l.trial_id = j.trial_id AND l.removed_at IS NULL
                     AND NOT (d.version_id = ANY (j.document_versions))
                     AND d.kind IN (SELECT jsonb_array_elements_text(r.requirements_text::jsonb -> 'document_kinds')))
        OR EXISTS (SELECT FROM core.trial_record_current c
                   WHERE c.trial_id = j.trial_id AND c.id IS DISTINCT FROM j.trial_record_id
                     AND c.fetched_at > r.started_at)
        OR EXISTS (SELECT FROM core.document_version v JOIN core.page_ocr o ON o.file_sha256 = v.file_sha256
                   WHERE v.id = ANY (j.document_versions) AND o.text IS NOT NULL AND o.created_at > r.started_at)) AS outdated,
       r.finished_at AS published_at, j.agreement, j.withdrawn_at, j.withdrawn_reason
FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
WHERE j.error IS NULL AND r.finished_at IS NOT NULL
ORDER BY j.trial_id, r.requirements, j.run_id DESC;
DROP TABLE checks.confirmation;
DROP INDEX core.llm_call_custom_id_idx;

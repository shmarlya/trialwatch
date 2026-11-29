-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- Which judgement is a trial's current one under a requirement set: its newest (by run id) without an error
-- in a finished run. checks.judgement_current found it with a DISTINCT ON over every judgement ever made, which
-- a page's `jc.trial_id = t.id` could not reach inside, so every page that used it sorted the whole judgement
-- history (the reports, several times per view: production, 2026-11). Kept here by triggers instead, the
-- answer is one indexed row away; the rule is the same.
CREATE TABLE checks.judgement_latest (
    trial_id bigint NOT NULL,
    requirements text NOT NULL,
    run_id bigint NOT NULL,
    PRIMARY KEY (trial_id, requirements)
);
CREATE INDEX judgement_latest_requirements_idx ON checks.judgement_latest (requirements, trial_id);
COMMENT ON TABLE checks.judgement_latest IS
    'each trial''s current judgement per requirement set (checks.judgement_current), kept by triggers';

-- Nothing finishes a run or adds a judgement between the copy below and its triggers being in place (an old
-- worker still running during a deploy): its judgements would be in neither, and nothing finds them again
LOCK TABLE checks.run, checks.judgement IN SHARE ROW EXCLUSIVE MODE;

INSERT INTO checks.judgement_latest (trial_id, requirements, run_id)
SELECT DISTINCT ON (j.trial_id, r.requirements) j.trial_id, r.requirements, j.run_id
  FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
 WHERE j.error IS NULL AND r.finished_at IS NOT NULL
 ORDER BY j.trial_id, r.requirements, j.run_id DESC;

-- A run's judgements become current when it finishes (whatever its status), unless a newer run's already are
CREATE FUNCTION checks.judgement_latest_on_finish() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO checks.judgement_latest AS l (trial_id, requirements, run_id)
    SELECT j.trial_id, NEW.requirements, j.run_id FROM checks.judgement j WHERE j.run_id = NEW.id AND j.error IS NULL
     -- by trial: two runs finishing at once take the trials' rows in the same order, never waiting on each other
     ORDER BY j.trial_id
    ON CONFLICT (trial_id, requirements) DO UPDATE SET run_id = excluded.run_id WHERE l.run_id < excluded.run_id;
    RETURN NULL;
END $$;
CREATE TRIGGER judgement_latest_on_finish AFTER UPDATE OF finished_at ON checks.run FOR EACH ROW
    WHEN (OLD.finished_at IS NULL AND NEW.finished_at IS NOT NULL) EXECUTE FUNCTION checks.judgement_latest_on_finish();

-- A judgement added to a run that has finished already is current at once, as the rule says
CREATE FUNCTION checks.judgement_latest_on_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO checks.judgement_latest AS l (trial_id, requirements, run_id)
    SELECT NEW.trial_id, r.requirements, NEW.run_id FROM checks.run r
     WHERE r.id = NEW.run_id AND r.finished_at IS NOT NULL
    ON CONFLICT (trial_id, requirements) DO UPDATE SET run_id = excluded.run_id WHERE l.run_id < excluded.run_id;
    RETURN NULL;
END $$;
CREATE TRIGGER judgement_latest_on_insert AFTER INSERT ON checks.judgement FOR EACH ROW
    WHEN (NEW.error IS NULL) EXECUTE FUNCTION checks.judgement_latest_on_insert();

-- Nothing changes a judgement's error or deletes one today; if something does, its trial's current judgement
-- is found again from the rest
CREATE FUNCTION checks.judgement_latest_recompute() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM checks.judgement_latest l USING checks.run r
     WHERE r.id = OLD.run_id AND l.trial_id = OLD.trial_id AND l.requirements = r.requirements;
    INSERT INTO checks.judgement_latest (trial_id, requirements, run_id)
    SELECT j.trial_id, r.requirements, max(j.run_id)
      FROM checks.judgement j JOIN checks.run r ON r.id = j.run_id
     WHERE j.trial_id = OLD.trial_id AND j.error IS NULL AND r.finished_at IS NOT NULL
       AND r.requirements = (SELECT requirements FROM checks.run WHERE id = OLD.run_id)
     GROUP BY j.trial_id, r.requirements;
    RETURN NULL;
END $$;
CREATE TRIGGER judgement_latest_recompute AFTER UPDATE OF error OR DELETE ON checks.judgement FOR EACH ROW
    EXECUTE FUNCTION checks.judgement_latest_recompute();

-- The same columns as before, from the kept row instead of a DISTINCT ON: a plain view, so a page's filter on
-- the trial reaches the tables' indexes, and a query that never reads `outdated` never works it out
CREATE OR REPLACE VIEW checks.judgement_current AS
SELECT j.run_id, j.trial_id, j.label, j.parts, j.trial_record_id, j.document_versions, j.served_by, j.duration_ms,
       -- the kept row's set (the run's, by construction): a filter on it reaches judgement_latest's indexes
       r.model, r.prompt, cur.requirements, r.started_at,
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
FROM checks.judgement_latest cur
JOIN checks.judgement j ON j.run_id = cur.run_id AND j.trial_id = cur.trial_id
JOIN checks.run r ON r.id = j.run_id
LEFT JOIN LATERAL (SELECT c.run_id, cr.started_at
                     FROM checks.confirmation c JOIN checks.run cr ON cr.id = c.run_id
                    WHERE c.trial_id = j.trial_id AND c.judgement_run_id = j.run_id AND cr.finished_at IS NOT NULL
                    ORDER BY c.run_id DESC LIMIT 1) k ON true;

-- migrate:down
SET LOCAL trialwatch.actor = '1';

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
DROP TRIGGER judgement_latest_recompute ON checks.judgement;
DROP TRIGGER judgement_latest_on_insert ON checks.judgement;
DROP TRIGGER judgement_latest_on_finish ON checks.run;
DROP FUNCTION checks.judgement_latest_recompute();
DROP FUNCTION checks.judgement_latest_on_insert();
DROP FUNCTION checks.judgement_latest_on_finish();
DROP TABLE checks.judgement_latest;

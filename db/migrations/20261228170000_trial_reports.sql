-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- What visitors report as wrong on a trial's page (ADR-014). It holds personal data: only admins read it, the
-- audit log leaves it out, and it is erased 12 months after the report is closed (db/feedback.py).
CREATE SCHEMA feedback;

CREATE TABLE feedback.trial_report (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    trial_id bigint NOT NULL REFERENCES core.trial (id),
    run_id bigint REFERENCES checks.run (id),
    email text,
    message text,
    status text NOT NULL DEFAULT 'open',
    closed_at timestamptz,
    closed_by bigint REFERENCES core.actor (id),
    note text,
    erased_at timestamptz,
    CONSTRAINT trial_report_status_check CHECK (status IN ('open', 'fixed', 'not an error', 'details deleted')),
    CONSTRAINT trial_report_closed_check
        CHECK ((status = 'open') = (closed_at IS NULL) AND (closed_at IS NULL) = (closed_by IS NULL))
);
COMMENT ON TABLE feedback.trial_report IS 'what a visitor reported as wrong on a trial''s page; personal data, for admins only';
COMMENT ON COLUMN feedback.trial_report.run_id IS 'the run whose result the page showed; NULL: it showed none';
COMMENT ON COLUMN feedback.trial_report.note IS 'what the admin who closed it wrote, for admins only';
COMMENT ON COLUMN feedback.trial_report.erased_at IS 'when the email, message and note were deleted';
CREATE INDEX trial_report_status_idx ON feedback.trial_report (status, created_at DESC);
CREATE INDEX trial_report_trial_idx ON feedback.trial_report (trial_id);

CREATE TRIGGER trial_report_audit AFTER INSERT OR DELETE OR UPDATE ON feedback.trial_report
    FOR EACH ROW EXECUTE FUNCTION core.audit('id', 'email,message,note');

-- migrate:down
DROP SCHEMA feedback CASCADE;

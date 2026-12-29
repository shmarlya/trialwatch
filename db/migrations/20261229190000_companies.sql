-- migrate:up
SET LOCAL trialwatch.actor = '1';

-- The companies whose programs may use what TrialWatch offers companies, and their access keys (ADR-016). Admins
-- manage them on /admin/companies. A key itself is never stored, only its SHA-256.
CREATE SCHEMA companies;

CREATE TABLE companies.company (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    created_by bigint NOT NULL REFERENCES core.actor (id),
    CONSTRAINT company_name_check
        CHECK (name = btrim(name) AND length(name) BETWEEN 1 AND 100 AND name !~ '[[:cntrl:]]')
);
COMMENT ON TABLE companies.company IS 'companies that may get an access key; for admins only';
CREATE UNIQUE INDEX company_name_idx ON companies.company (lower(name));

CREATE TABLE companies.access_key (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id bigint NOT NULL REFERENCES companies.company (id),
    key_sha256 bytea NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    created_by bigint NOT NULL REFERENCES core.actor (id),
    ended_at timestamptz,
    ended_by bigint REFERENCES core.actor (id),
    CONSTRAINT access_key_key_sha256_check CHECK (length(key_sha256) = 32),
    CONSTRAINT access_key_ended_check CHECK ((ended_at IS NULL) = (ended_by IS NULL))
);
COMMENT ON TABLE companies.access_key IS 'every key a company got, as its SHA-256: the key itself is shown once and never stored';
COMMENT ON COLUMN companies.access_key.ended_at IS 'when an admin revoked or replaced it; NULL: it works';
-- a company has one key that works, at most
CREATE UNIQUE INDEX access_key_working_idx ON companies.access_key (company_id) WHERE ended_at IS NULL;

CREATE TRIGGER company_audit AFTER INSERT OR DELETE OR UPDATE ON companies.company
    FOR EACH ROW EXECUTE FUNCTION core.audit('id');
CREATE TRIGGER access_key_audit AFTER INSERT OR DELETE OR UPDATE ON companies.access_key
    FOR EACH ROW EXECUTE FUNCTION core.audit('id', 'key_sha256');

-- migrate:down
DROP SCHEMA companies CASCADE;

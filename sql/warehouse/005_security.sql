-- =============================================================================
-- Security for the data API: identities, API keys and an append-only audit log.
-- The API itself connects as a separate, least-privilege database role (imari_api),
-- created and granted by imari/api/admin.py:ensure_api_role().
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS security;
-- dbt builds the marts here; created now so the API role can be granted access on a fresh database.
CREATE SCHEMA IF NOT EXISTS mart;

CREATE TABLE IF NOT EXISTS security.api_user (
    user_id             bigserial PRIMARY KEY,
    username            text NOT NULL UNIQUE,
    password_hash       text NOT NULL,          -- Argon2id: slow and salted, never the password
    role                text NOT NULL,          -- see config/governance/access.yml
    institution_code    text,                   -- set for the 'institution' role (row-level security)
    is_active           boolean NOT NULL DEFAULT true,
    created_at          timestamptz NOT NULL DEFAULT now(),
    CHECK (role <> 'institution' OR institution_code IS NOT NULL)
);

-- API keys for services (e.g. the AI agent). Format: imk_<prefix>_<secret>.
-- Only a SHA-256 of the secret is stored; the full key is shown once, at creation.
CREATE TABLE IF NOT EXISTS security.api_key (
    key_id              bigserial PRIMARY KEY,
    prefix              text NOT NULL UNIQUE,   -- public part, used to find the key
    secret_sha256       text NOT NULL,
    name                text NOT NULL,          -- which service uses it
    role                text NOT NULL,
    institution_code    text,
    expires_at          timestamptz NOT NULL,   -- every key expires
    revoked_at          timestamptz,
    last_used_at        timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    CHECK (role <> 'institution' OR institution_code IS NOT NULL)
);

-- Every request, allowed or denied. Append-only: nothing can change or erase history.
CREATE TABLE IF NOT EXISTS security.audit_log (
    audit_id            bigserial PRIMARY KEY,
    at                  timestamptz NOT NULL DEFAULT now(),
    request_id          text NOT NULL,
    principal           text,                   -- user:alice / key:agent / NULL if unauthenticated
    role                text,
    method              text NOT NULL,
    path                text NOT NULL,
    query               text,
    status              integer NOT NULL,
    dataset             text,
    classification      text,                   -- of the data returned
    rows_returned       integer,
    duration_ms         numeric(10, 1),
    client_ip           text
);
CREATE INDEX IF NOT EXISTS ix_audit_at ON security.audit_log (at);
CREATE INDEX IF NOT EXISTS ix_audit_principal ON security.audit_log (principal, at);

CREATE OR REPLACE FUNCTION security.audit_log_is_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'security.audit_log is append-only (% refused)', TG_OP;
END $$;

DROP TRIGGER IF EXISTS audit_log_no_update ON security.audit_log;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON security.audit_log
    FOR EACH ROW EXECUTE FUNCTION security.audit_log_is_append_only();
DROP TRIGGER IF EXISTS audit_log_no_truncate ON security.audit_log;
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON security.audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION security.audit_log_is_append_only();

CREATE TABLE personal_api_key (
    key_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    token_hash digest256 NOT NULL UNIQUE,
    org_id bigint NOT NULL,
    principal_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80 AND btrim(name) <> ''),
    issued_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    expires_at timestamptz NOT NULL CHECK (isfinite(expires_at) AND expires_at > issued_at),
    revoked_at timestamptz CHECK (revoked_at >= issued_at),
    FOREIGN KEY (org_id, principal_id) REFERENCES local_account,
    FOREIGN KEY (org_id, workspace_id, principal_id) REFERENCES membership (org_id, workspace_id, principal_id)
);
CREATE INDEX personal_keys_by_owner ON personal_api_key (org_id, principal_id, key_id DESC);
CREATE TRIGGER fixed BEFORE UPDATE ON personal_api_key FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER final_revocation BEFORE UPDATE ON personal_api_key FOR EACH ROW
    WHEN (OLD.revoked_at IS NOT NULL) EXECUTE FUNCTION fixed_fields();

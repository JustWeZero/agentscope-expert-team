-- Only the trusted identity service can enumerate memberships before a scope exists.
CREATE VIEW identity_membership AS
    SELECT scope_id, org_id, workspace_id, principal_id, enabled FROM membership;
REVOKE ALL ON identity_membership FROM PUBLIC;

CREATE TABLE local_account (
    org_id bigint,
    principal_id bigint,
    email text NOT NULL UNIQUE CHECK (email = lower(btrim(email)) AND length(email) BETWEEN 3 AND 254),
    salt bytea NOT NULL CHECK (octet_length(salt) = 16),
    password_hash digest256 NOT NULL,
    last_workspace_id bigint NOT NULL,
    PRIMARY KEY (org_id, principal_id),
    FOREIGN KEY (org_id, principal_id) REFERENCES principal,
    FOREIGN KEY (org_id, last_workspace_id, principal_id) REFERENCES membership (org_id, workspace_id, principal_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON local_account FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('last_workspace_id');

CREATE TABLE login_session (
    token_hash digest256 PRIMARY KEY,
    org_id bigint NOT NULL,
    principal_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    issued_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    expires_at timestamptz NOT NULL DEFAULT statement_timestamp() + interval '12 hours',
    CHECK (expires_at > issued_at AND expires_at <= issued_at + interval '12 hours'),
    FOREIGN KEY (org_id, principal_id) REFERENCES local_account,
    FOREIGN KEY (org_id, workspace_id, principal_id) REFERENCES membership (org_id, workspace_id, principal_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON login_session FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('workspace_id');
CREATE INDEX session_expiry ON login_session (expires_at);

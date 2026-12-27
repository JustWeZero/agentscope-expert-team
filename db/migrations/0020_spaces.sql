ALTER TABLE workspace
    ADD COLUMN name text CHECK (length(btrim(name)) BETWEEN 1 AND 40),
    ADD COLUMN archived_at timestamptz,
    ADD CHECK (archived_at IS NULL OR kind = 'shared');
DROP TRIGGER fixed ON workspace;
CREATE TRIGGER fixed BEFORE UPDATE ON workspace FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('kind','archived_at');

ALTER TABLE membership ADD COLUMN is_admin boolean NOT NULL DEFAULT false;
DROP TRIGGER fixed ON membership;
CREATE TRIGGER fixed BEFORE UPDATE ON membership FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('enabled','is_admin');
UPDATE membership m SET is_admin=true
FROM workspace w, principal p
WHERE (m.org_id,m.workspace_id)=(w.org_id,w.workspace_id)
  AND (m.org_id,m.principal_id)=(p.org_id,p.principal_id)
  AND w.kind='public' AND p.is_owner;

CREATE OR REPLACE VIEW identity_membership AS
    SELECT scope_id, org_id, workspace_id, principal_id, enabled, is_admin FROM membership;

CREATE TABLE space_invitation (
    org_id bigint,
    workspace_id bigint,
    principal_id bigint,
    issued_by bigint NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT statement_timestamp() + interval '24 hours',
    PRIMARY KEY (org_id, workspace_id, principal_id),
    FOREIGN KEY (org_id,workspace_id,issued_by) REFERENCES membership(org_id,workspace_id,principal_id),
    FOREIGN KEY (org_id,principal_id) REFERENCES local_account
);
CREATE INDEX invited_principal ON space_invitation (org_id, principal_id, expires_at DESC);

CREATE TABLE member_avatar (
    org_id bigint,
    principal_id bigint,
    png bytea NOT NULL CHECK (octet_length(png) BETWEEN 1 AND 40000),
    PRIMARY KEY (org_id,principal_id),
    FOREIGN KEY (org_id,principal_id) REFERENCES local_account
);

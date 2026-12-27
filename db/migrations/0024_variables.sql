CREATE TABLE runtime_variable (
    variable_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    org_id bigint NOT NULL REFERENCES organization,
    workspace_id bigint,
    owner_id bigint,
    name text NOT NULL CHECK (name ~ '^[A-Z_][A-Z0-9_]{0,63}$'),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    CHECK ((workspace_id IS NULL) = (owner_id IS NULL)),
    FOREIGN KEY (org_id, owner_id) REFERENCES local_account,
    FOREIGN KEY (org_id, workspace_id, owner_id)
        REFERENCES membership (org_id, workspace_id, principal_id),
    UNIQUE (variable_id, org_id),
    UNIQUE NULLS NOT DISTINCT (org_id, workspace_id, owner_id, name)
);

CREATE TRIGGER fixed BEFORE UPDATE ON runtime_variable FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('version');

CREATE TABLE runtime_variable_grant (
    variable_id bigint NOT NULL,
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    host text NOT NULL CHECK (length(host) BETWEEN 1 AND 253),
    ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) > 28),
    PRIMARY KEY (variable_id, workspace_id, host),
    FOREIGN KEY (variable_id, org_id) REFERENCES runtime_variable (variable_id, org_id) ON DELETE CASCADE,
    FOREIGN KEY (org_id, workspace_id) REFERENCES workspace
);

CREATE TABLE runtime_variable_reference (
    scope_id bigint NOT NULL,
    task_id bigint NOT NULL,
    call_id nonempty NOT NULL,
    lease_epoch bigint NOT NULL CHECK (lease_epoch > 0),
    name text NOT NULL,
    host text NOT NULL,
    variable_id bigint NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    placeholder uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    redemptions bigint NOT NULL DEFAULT 0 CHECK (redemptions >= 0),
    PRIMARY KEY (scope_id, task_id, call_id, lease_epoch, name),
    FOREIGN KEY (scope_id, task_id, call_id) REFERENCES tool_call ON DELETE CASCADE
);

CREATE TRIGGER fixed BEFORE UPDATE ON runtime_variable_reference FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('redemptions');

ALTER TABLE runtime_variable ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_variable_visible ON runtime_variable FOR SELECT USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint AND (
        owner_id IS NULL OR (
            workspace_id=nullif(current_setting('app.workspace_id',true),'')::bigint
            AND owner_id=nullif(current_setting('app.principal_id',true),'')::bigint
        )
    )
);
CREATE POLICY runtime_variable_manage ON runtime_variable USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint AND (
        (workspace_id=nullif(current_setting('app.workspace_id',true),'')::bigint
        AND owner_id=nullif(current_setting('app.principal_id',true),'')::bigint)
        OR (owner_id IS NULL AND EXISTS (
            SELECT FROM principal p WHERE p.org_id=runtime_variable.org_id
                AND p.principal_id=nullif(current_setting('app.principal_id',true),'')::bigint
                AND (p.is_owner OR p.is_admin)
        ))
    )
);

CREATE POLICY runtime_variable_runner_lock ON runtime_variable FOR UPDATE USING (
    current_user='aet_runner' AND org_id=nullif(current_setting('app.org_id',true),'')::bigint AND (
        owner_id IS NULL OR (
            workspace_id=nullif(current_setting('app.workspace_id',true),'')::bigint
            AND owner_id=nullif(current_setting('app.principal_id',true),'')::bigint
        )
    )
) WITH CHECK (false);

ALTER TABLE runtime_variable_grant ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_variable_grant_visible ON runtime_variable_grant FOR SELECT USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint
    AND workspace_id=nullif(current_setting('app.workspace_id',true),'')::bigint
    AND EXISTS (SELECT FROM runtime_variable v WHERE v.variable_id=runtime_variable_grant.variable_id)
);
CREATE POLICY runtime_variable_grant_manage ON runtime_variable_grant USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint AND EXISTS (
        SELECT FROM runtime_variable v WHERE v.variable_id=runtime_variable_grant.variable_id AND (
            (v.owner_id=nullif(current_setting('app.principal_id',true),'')::bigint
            AND v.workspace_id=runtime_variable_grant.workspace_id)
            OR (v.owner_id IS NULL AND EXISTS (
                SELECT FROM principal p WHERE p.org_id=v.org_id
                    AND p.principal_id=nullif(current_setting('app.principal_id',true),'')::bigint
                    AND (p.is_owner OR p.is_admin)
            ))
        )
    )
);

ALTER TABLE runtime_variable_reference ENABLE ROW LEVEL SECURITY;
CREATE POLICY owned_runtime_variable_reference ON runtime_variable_reference USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
);

ALTER TABLE management_event DROP CONSTRAINT management_event_operation_check;
ALTER TABLE management_event ADD CHECK (operation IN (
    'preferences.update','prompt.create','prompt.update','prompt.delete',
    'registration.update','registration.invite','model.create','model.verify',
    'model.verified','model.unknown','model.failed','model.publish','model.disable',
    'variable.create','variable.rotate','variable.revoke','variable.delete'
));

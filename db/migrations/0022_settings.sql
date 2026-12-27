CREATE TRIGGER fixed BEFORE UPDATE ON principal FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('is_admin');

CREATE TABLE account_preference (
    org_id bigint,
    principal_id bigint,
    send_mode text NOT NULL CHECK (send_mode IN ('enter','ctrl_enter')),
    PRIMARY KEY (org_id,principal_id),
    FOREIGN KEY (org_id,principal_id) REFERENCES local_account
);

CREATE TABLE prompt_template (
    prompt_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    org_id bigint NOT NULL REFERENCES organization,
    owner_id bigint,
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 60),
    body text NOT NULL CHECK (length(body) BETWEEN 1 AND 8000 AND btrim(body) <> ''),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    FOREIGN KEY (org_id,owner_id) REFERENCES local_account,
    UNIQUE NULLS NOT DISTINCT (org_id,owner_id,name)
);

ALTER TABLE account_preference ENABLE ROW LEVEL SECURITY;
CREATE POLICY private_preferences ON account_preference USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint AND
    principal_id=nullif(current_setting('app.principal_id',true),'')::bigint
);
ALTER TABLE prompt_template ENABLE ROW LEVEL SECURITY;
CREATE POLICY visible_prompts ON prompt_template FOR SELECT USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint AND
    (owner_id IS NULL OR owner_id=nullif(current_setting('app.principal_id',true),'')::bigint)
);
CREATE POLICY editable_prompts ON prompt_template USING (
    org_id=nullif(current_setting('app.org_id',true),'')::bigint AND
    (owner_id=nullif(current_setting('app.principal_id',true),'')::bigint OR
     (owner_id IS NULL AND EXISTS (
        SELECT FROM principal p WHERE p.org_id=prompt_template.org_id
          AND p.principal_id=nullif(current_setting('app.principal_id',true),'')::bigint
          AND (p.is_owner OR p.is_admin)
     )))
);

CREATE TABLE management_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope_id bigint NOT NULL REFERENCES membership,
    channel text NOT NULL CHECK (channel IN ('api','tool')),
    operation text NOT NULL CHECK (operation IN
      ('preferences.update','prompt.create','prompt.update','prompt.delete',
       'registration.update','registration.invite')),
    resource_id bigint,
    version integer,
    outcome text NOT NULL CHECK (outcome IN ('allowed','denied')),
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX management_history ON management_event (scope_id,event_id DESC);

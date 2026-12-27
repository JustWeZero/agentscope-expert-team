CREATE TABLE model_release (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope_id bigint NOT NULL REFERENCES membership,
    provider nonempty NOT NULL,
    model nonempty NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    protocol text NOT NULL CHECK (protocol IN ('chat','responses')),
    stream boolean NOT NULL,
    temperature double precision CHECK (temperature BETWEEN 0 AND 2),
    max_output_tokens integer CHECK (max_output_tokens BETWEEN 1 AND context_limit),
    effort text NOT NULL CHECK (effort IN ('default','off','low','medium','high')),
    context_limit integer NOT NULL CHECK (context_limit BETWEEN 2048 AND 10000000),
    route_ref uuid NOT NULL UNIQUE,
    credential_version uuid NOT NULL UNIQUE,
    sealed bytea NOT NULL,
    base nonempty NOT NULL,
    status text NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','verifying','verified','published','disabled','failed','unknown')),
    verification_started timestamptz,
    report jsonb,
    reason text,
    UNIQUE (scope_id,provider,model,version),
    CHECK (status NOT IN ('published','verified') OR report IS NOT NULL)
);

CREATE TRIGGER fixed BEFORE UPDATE ON model_release FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('status','verification_started','reason','report');

CREATE FUNCTION check_model_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT (
        (OLD.status='draft' AND NEW.status='verifying') OR
        (OLD.status='verifying' AND NEW.status IN ('verified','unknown','failed')) OR
        (OLD.status='verified' AND NEW.status='published') OR
        (OLD.status<>'disabled' AND NEW.status='disabled')
    ) THEN
        RAISE EXCEPTION 'invalid model transition' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER model_transition BEFORE UPDATE ON model_release FOR EACH ROW
    EXECUTE FUNCTION check_model_transition();

ALTER TABLE model_release ENABLE ROW LEVEL SECURITY;
CREATE POLICY personal_models ON model_release USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND
    EXISTS (
        SELECT FROM identity_membership m JOIN workspace w USING(org_id,workspace_id)
        WHERE m.scope_id=model_release.scope_id AND m.enabled AND w.kind='personal'
          AND w.personal_owner=m.principal_id AND w.archived_at IS NULL
    )
);
ALTER TABLE management_event DROP CONSTRAINT management_event_operation_check;
ALTER TABLE management_event ADD CHECK (operation IN
    ('preferences.update','prompt.create','prompt.update','prompt.delete',
     'registration.update','registration.invite','model.create','model.verify',
     'model.verified','model.unknown','model.failed','model.publish','model.disable'));

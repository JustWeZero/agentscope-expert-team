-- Connections and expert releases use existing scoped immutable resource versions.
CREATE TABLE model_binding (
    scope_id bigint,
    resource_id bigint,
    version integer,
    binding_ref uuid NOT NULL UNIQUE,
    model_id bigint NOT NULL,
    model_version integer NOT NULL,
    mode text NOT NULL CHECK (mode IN ('live','controlled','deterministic')),
    revoked_at timestamptz,
    PRIMARY KEY (scope_id, resource_id, version),
    UNIQUE (scope_id, binding_ref, mode),
    FOREIGN KEY (scope_id, resource_id, version) REFERENCES resource_version,
    FOREIGN KEY (scope_id, model_id, model_version) REFERENCES resource_version,
    CHECK (resource_id <> model_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON model_binding FOR EACH ROW EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER revoke BEFORE UPDATE ON model_binding FOR EACH ROW EXECUTE FUNCTION revoke_once();

-- One billable generation per direct task step, including across attempts.
CREATE TABLE model_call (
    scope_id bigint,
    task_id bigint,
    attempt_no integer NOT NULL,
    lease_epoch bigint NOT NULL CHECK (lease_epoch > 0),
    step_no integer CHECK (step_no > 0),
    binding_ref uuid NOT NULL,
    mode text NOT NULL,
    request_id uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    outcome nonempty NOT NULL DEFAULT 'sending' CHECK (outcome IN (
        'sending','completed','interrupted','callback_failed','execution_revoked','timeout',
        'cancelled','transport_unknown','ledger_unknown','authentication','binding_invalid',
        'binding_revoked','configuration_changed','configuration_missing','credential_unavailable',
        'definition_changed','filtered','forbidden','incomplete','invalid_identifier','invalid_stream',
        'invalid_tool','invalid_usage','ledger_conflict','length','missing_finish','missing_terminal',
        'mixed_generation','mode_mismatch','model_disabled','rate_limited','refused','response_too_large',
        'sensitive_response','unexpected_source','unsupported_finish','upstream_rejected','upstream_unknown')),
    provider_request_id varchar(160),
    generation_id varchar(160),
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    first_ms double precision CHECK (first_ms >= 0),
    provider_ms double precision CHECK (provider_ms >= 0),
    PRIMARY KEY(scope_id, task_id, step_no),
    FOREIGN KEY(scope_id, task_id, attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY(scope_id, binding_ref, mode) REFERENCES model_binding(scope_id, binding_ref, mode),
    CHECK ((outcome = 'sending') = (finished_at IS NULL)),
    CHECK ((input_tokens IS NULL) = (output_tokens IS NULL)),
    CHECK (outcome <> 'completed' OR (generation_id IS NOT NULL AND first_ms IS NOT NULL))
);
CREATE TRIGGER fixed BEFORE UPDATE ON model_call FOR EACH ROW
    WHEN (OLD.finished_at IS NOT NULL OR NEW.finished_at IS NULL) EXECUTE FUNCTION fixed_fields();

ALTER TABLE model_binding ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON model_binding USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
ALTER TABLE model_call ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON model_call USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

-- Commands and services without catalogue privileges must not acquire those privileges.
-- Legacy releases without a model binding still participate in the P1-06..10 protocols.
CREATE FUNCTION guard_model_dispatch() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    grant_row record;
BEGIN
    -- execution() already serializes these transactions. Reuse its task lock for
    -- the fence and take a fresh snapshot before consulting the other ledger.
    PERFORM FROM public.task WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id FOR UPDATE;
    SELECT b.binding_ref,b.mode,
           b.revoked_at IS NULL AND m.revoked_at IS NULL AND e.revoked_at IS NULL
           AND e.binding_ref=b.binding_ref AND a.kind='agent' AND c.kind='model' AS allowed
    INTO grant_row
    FROM public.task t
    JOIN public.model_binding b USING(scope_id,resource_id,version)
    JOIN public.resource_version e USING(scope_id,resource_id,version)
    JOIN public.resource a USING(scope_id,resource_id)
    JOIN public.resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN public.resource c ON (c.scope_id,c.resource_id)=(m.scope_id,m.resource_id)
    WHERE t.scope_id=NEW.scope_id AND t.task_id=NEW.task_id
    FOR SHARE OF b,m,e;
    IF FOUND AND NOT grant_row.allowed THEN
        RAISE EXCEPTION 'model authorization revoked' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='model_call' THEN
        IF grant_row.binding_ref IS DISTINCT FROM NEW.binding_ref OR grant_row.mode IS DISTINCT FROM NEW.mode THEN
            RAISE EXCEPTION 'model binding mismatch' USING ERRCODE='23514';
        END IF;
        IF EXISTS (SELECT FROM public.checkpoint WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
            AND call_path='root' AND step_no>=NEW.step_no) THEN
            RAISE EXCEPTION 'step already saved' USING ERRCODE='23514',CONSTRAINT='model_step_closed';
        END IF;
    ELSIF TG_TABLE_NAME='checkpoint' THEN
        IF NEW.call_path='root' AND EXISTS (
            SELECT FROM public.model_call WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
            AND step_no=NEW.step_no AND outcome<>'completed') THEN
            RAISE EXCEPTION 'model call incomplete' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_model_dispatch() FROM PUBLIC;
CREATE TRIGGER model_dispatch BEFORE INSERT ON step FOR EACH ROW EXECUTE FUNCTION guard_model_dispatch();
CREATE TRIGGER model_dispatch BEFORE INSERT ON checkpoint FOR EACH ROW EXECUTE FUNCTION guard_model_dispatch();
CREATE TRIGGER model_dispatch BEFORE INSERT ON operation FOR EACH ROW EXECUTE FUNCTION guard_model_dispatch();
CREATE TRIGGER model_send BEFORE UPDATE ON operation FOR EACH ROW
    WHEN (OLD.observation='prepared' AND NEW.observation='sending') EXECUTE FUNCTION guard_model_dispatch();
CREATE TRIGGER model_dispatch BEFORE INSERT ON model_call FOR EACH ROW EXECUTE FUNCTION guard_model_dispatch();

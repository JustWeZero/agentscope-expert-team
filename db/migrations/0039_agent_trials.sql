CREATE TABLE agent_trial (
    scope_id bigint,
    trial_id bigint GENERATED ALWAYS AS IDENTITY,
    agent_id bigint NOT NULL,
    draft_revision integer NOT NULL,
    mode text NOT NULL CHECK (mode IN ('simulate','live')),
    permissions jsonb NOT NULL CHECK (jsonb_typeof(permissions)='object'),
    namespace uuid NOT NULL DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    hidden_at timestamptz,
    PRIMARY KEY (scope_id,trial_id),
    FOREIGN KEY (scope_id,agent_id,draft_revision)
        REFERENCES agent_draft_revision(scope_id,agent_id,revision)
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_trial FOR EACH ROW EXECUTE FUNCTION fixed_fields('hidden_at');

CREATE TABLE agent_trial_plan (
    scope_id bigint,
    plan_id uuid DEFAULT gen_random_uuid(),
    trial_id bigint,
    agent_id bigint NOT NULL,
    draft_revision integer NOT NULL,
    mode text NOT NULL CHECK (mode IN ('simulate','live')),
    input_hash digest256 NOT NULL,
    approval_hash digest256 NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '5 minutes',
    PRIMARY KEY (scope_id,plan_id),
    FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial,
    FOREIGN KEY (scope_id,agent_id,draft_revision)
        REFERENCES agent_draft_revision(scope_id,agent_id,revision)
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_trial_plan FOR EACH ROW EXECUTE FUNCTION fixed_fields();

ALTER TABLE conversation ADD COLUMN trial_id bigint,
    ADD FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial,
    ADD UNIQUE (scope_id,trial_id);
ALTER TABLE resource ADD COLUMN trial_id bigint,
    ADD FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial,
    ADD UNIQUE (scope_id,trial_id), ADD CHECK (trial_id IS NULL OR kind='agent');

CREATE TABLE agent_trial_receipt (
    scope_id bigint,
    key_hash digest256,
    request_hash digest256 NOT NULL,
    plan_id uuid NOT NULL,
    trial_id bigint NOT NULL,
    root_id bigint NOT NULL,
    PRIMARY KEY (scope_id,key_hash),
    UNIQUE (scope_id,plan_id),
    FOREIGN KEY (scope_id,plan_id) REFERENCES agent_trial_plan,
    FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial,
    FOREIGN KEY (scope_id,root_id) REFERENCES root_task
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_trial_receipt FOR EACH ROW EXECUTE FUNCTION fixed_fields();

ALTER TABLE agent_trial ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_trial_plan ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_trial_receipt ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON agent_trial USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE POLICY own ON agent_trial_plan USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE POLICY own ON agent_trial_receipt USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

CREATE FUNCTION trial_dispatch_role() RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog AS $$
    SELECT coalesce(pg_has_role(current_user,to_regrole('aet_scheduler'),'USAGE'),false)
$$;

CREATE FUNCTION trial_domain(tid bigint) RETURNS boolean LANGUAGE sql STABLE
SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT tid IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint
        OR public.trial_dispatch_role()
$$;

CREATE POLICY execution_domain ON conversation AS RESTRICTIVE USING (trial_domain(trial_id));
CREATE POLICY execution_domain ON resource AS RESTRICTIVE USING (trial_domain(trial_id));
CREATE POLICY execution_domain ON resource_version AS RESTRICTIVE USING (
    EXISTS (SELECT FROM resource x WHERE (x.scope_id,x.resource_id)=(resource_version.scope_id,resource_version.resource_id))
);
CREATE POLICY execution_domain ON root_task AS RESTRICTIVE USING (
    trial_dispatch_role() OR EXISTS (SELECT FROM conversation c
        WHERE (c.scope_id,c.conversation_id)=(root_task.scope_id,root_task.conversation_id))
);
CREATE POLICY execution_domain ON task AS RESTRICTIVE USING (
    trial_dispatch_role() OR EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.root_id)=(task.scope_id,task.root_id))
);
CREATE POLICY execution_domain ON revision AS RESTRICTIVE USING (
    trial_dispatch_role() OR EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.root_id)=(revision.scope_id,revision.root_id))
);
CREATE POLICY execution_domain ON receipt AS RESTRICTIVE USING (
    root_id IS NULL OR EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.root_id)=(receipt.scope_id,receipt.root_id))
);

CREATE FUNCTION trial_task_visible(sid bigint, tid bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.task t JOIN public.root_task r USING(scope_id,root_id)
        JOIN public.conversation c USING(scope_id,conversation_id)
        WHERE (t.scope_id,t.task_id)=(sid,tid)
          AND c.trial_id IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint
          AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
    )
$$;
REVOKE ALL ON FUNCTION trial_task_visible(bigint,bigint) FROM PUBLIC;

CREATE POLICY execution_domain ON event AS RESTRICTIVE USING (
    trial_dispatch_role() OR trial_task_visible(scope_id,task_id)
);
CREATE POLICY execution_domain ON expert_output AS RESTRICTIVE USING (
    trial_dispatch_role() OR trial_task_visible(scope_id,task_id)
);
CREATE POLICY execution_domain ON question AS RESTRICTIVE USING (
    trial_dispatch_role() OR trial_task_visible(scope_id,task_id)
);

CREATE FUNCTION guard_trial_task() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    conversation_trial bigint;
    resource_trial bigint;
BEGIN
    SELECT c.trial_id INTO STRICT conversation_trial FROM public.conversation c
    JOIN public.root_task r USING(scope_id,conversation_id)
    WHERE (r.scope_id,r.root_id)=(NEW.scope_id,NEW.root_id);
    SELECT x.trial_id INTO STRICT resource_trial FROM public.resource x
    WHERE (x.scope_id,x.resource_id)=(NEW.scope_id,NEW.resource_id);
    IF conversation_trial IS DISTINCT FROM resource_trial THEN
        RAISE EXCEPTION 'task and resource execution domains differ' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_trial_task() FROM PUBLIC;
CREATE TRIGGER trial_domain BEFORE INSERT OR UPDATE OF root_id,resource_id ON task
    FOR EACH ROW EXECUTE FUNCTION guard_trial_task();

CREATE VIEW agent_trial_index WITH (security_barrier=true) AS
    SELECT t.scope_id,t.trial_id,t.agent_id,t.draft_revision,t.mode,t.permissions,t.created_at,t.hidden_at,
           c.conversation_id,r.root_id,r.state
    FROM agent_trial t JOIN conversation c USING(scope_id,trial_id)
    JOIN membership m USING(scope_id) JOIN workspace w USING(org_id,workspace_id)
    JOIN LATERAL (SELECT x.root_id,x.state FROM root_task x
        WHERE (x.scope_id,x.conversation_id)=(c.scope_id,c.conversation_id)
        ORDER BY x.root_id DESC LIMIT 1) r ON true
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND w.archived_at IS NULL;
REVOKE ALL ON agent_trial_index FROM PUBLIC;

CREATE FUNCTION lock_trial_draft(sid bigint, tid bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM FROM public.agent_trial t JOIN public.agent_draft d USING(scope_id,agent_id)
    WHERE (t.scope_id,t.trial_id)=(sid,tid) AND t.draft_revision=d.revision
      AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND tid=nullif(current_setting('app.trial_id',true),'')::bigint
    FOR SHARE OF d;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION lock_trial_draft(bigint,bigint) FROM PUBLIC;

-- User-facing accounting never adds trial charges to a formal conversation.
CREATE VIEW formal_model_usage AS
    SELECT m.scope_id,m.task_id,m.request_id,m.input_tokens,m.output_tokens,m.outcome
    FROM model_call m JOIN task t USING(scope_id,task_id)
    JOIN root_task r USING(scope_id,root_id) JOIN conversation c USING(scope_id,conversation_id)
    WHERE c.trial_id IS NULL;
CREATE VIEW trial_model_usage AS
    SELECT c.trial_id,m.scope_id,m.task_id,m.request_id,m.input_tokens,m.output_tokens,m.outcome
    FROM model_call m JOIN task t USING(scope_id,task_id)
    JOIN root_task r USING(scope_id,root_id) JOIN conversation c USING(scope_id,conversation_id)
    WHERE c.trial_id IS NOT NULL;
REVOKE ALL ON formal_model_usage,trial_model_usage FROM PUBLIC;

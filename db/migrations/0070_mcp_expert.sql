-- An MCP expert has an execution binding, but no model or inference history.
CREATE TABLE mcp_expert (
    scope_id bigint,
    resource_id bigint,
    version integer,
    name nonempty NOT NULL,
    ref jsonb NOT NULL,
    trial_id bigint,
    simulated boolean NOT NULL,
    PRIMARY KEY(scope_id,resource_id,version),
    FOREIGN KEY(scope_id,resource_id,version) REFERENCES resource_version,
    FOREIGN KEY(scope_id,trial_id) REFERENCES agent_trial,
    UNIQUE(scope_id,trial_id),
    CHECK (NOT simulated OR trial_id IS NOT NULL)
);
ALTER TABLE mcp_expert ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON mcp_expert USING (
    scope_id IN (SELECT scope_id FROM membership WHERE enabled) AND trial_domain(trial_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_expert FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE FUNCTION bind_mcp_expert(sid bigint, draft bigint, ver integer, trial bigint)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE doc jsonb; ref jsonb; rid bigint; run_mode text; head integer;
BEGIN
    SELECT r.content,d.revision INTO STRICT doc,head
        FROM public.agent_draft d JOIN public.agent_draft_revision r USING(scope_id,agent_id,revision)
        WHERE (d.scope_id,d.agent_id)=(sid,draft) AND d.kind='external'
          AND sid=nullif(current_setting('app.scope_id',true),'')::bigint FOR UPDATE OF d;
    IF trial IS NOT NULL THEN
        SELECT mode INTO STRICT run_mode FROM public.agent_trial
            WHERE (scope_id,trial_id,agent_id,draft_revision)=(sid,trial,draft,head)
              AND trial=nullif(current_setting('app.trial_id',true),'')::bigint AND ver=1;
    ELSE
        SELECT p.resource_id INTO rid FROM public.agent_publication p
            WHERE (p.scope_id,p.agent_id)=(sid,draft) ORDER BY version DESC LIMIT 1;
    END IF;
    ref := doc->'connection';
    PERFORM FROM public.mcp_publication p
        WHERE (p.connection_id,p.version)=((ref->>'id')::bigint,(ref->>'version')::integer)
          AND ref->>'origin'='personal' AND p.scope_id=sid
          AND p.report->'tools'->(ref->>'tool')->>'fingerprint'=ref->>'fingerprint'
          AND EXISTS (SELECT FROM jsonb_array_elements(p.draft->'capabilities') c WHERE c->>'tool'=ref->>'tool')
          AND public.lock_mcp_publication(p.connection_id,p.version);
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    IF rid IS NULL THEN
        INSERT INTO public.resource(scope_id,kind,name,trial_id)
            VALUES(sid,'agent','mcp/'||gen_random_uuid(),trial) RETURNING resource_id INTO rid;
    END IF;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,rid,ver,sha256(convert_to(doc::text,'UTF8')),gen_random_uuid());
    INSERT INTO public.mcp_expert VALUES(sid,rid,ver,doc->>'name',ref,trial,coalesce(run_mode='simulate',false));
    RETURN rid;
END $$;
REVOKE ALL ON FUNCTION bind_mcp_expert(bigint,bigint,integer,bigint) FROM PUBLIC;

CREATE VIEW mcp_release WITH (security_barrier=true) AS
    SELECT x.scope_id,x.resource_id,x.version,x.name,
        (v.revoked_at IS NULL AND p.disabled_at IS NULL AND c.revoked_at IS NULL
         AND (x.trial_id IS NOT NULL OR (a.agent_id IS NOT NULL AND a.disabled_at IS NULL))) AS available
    FROM mcp_expert x JOIN resource_version v USING(scope_id,resource_id,version)
    JOIN membership m USING(scope_id) JOIN workspace w USING(org_id,workspace_id)
    JOIN mcp_publication p ON (p.connection_id,p.version)=((x.ref->>'id')::bigint,(x.ref->>'version')::integer)
    JOIN mcp_credential c ON (c.credential_id,c.version)=
        ((p.draft->>'credential_id')::bigint,(p.draft->>'credential_version')::integer)
    LEFT JOIN agent_publication a ON (a.scope_id,a.resource_id,a.version)=(x.scope_id,x.resource_id,x.version)
    WHERE trial_domain(x.trial_id) AND x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND p.scope_id=x.scope_id AND m.enabled AND w.archived_at IS NULL;

CREATE VIEW execution_binding WITH (security_invoker=true) AS
    SELECT scope_id,resource_id,version FROM model_binding
    UNION ALL SELECT scope_id,resource_id,version FROM mcp_expert;

CREATE OR REPLACE VIEW preset_release WITH (security_barrier=true) AS
    SELECT p.scope_id,p.resource_id,p.version,coalesce(d.name,p.name)::nonempty AS name,
           p.available AND (x.resource_id IS NULL OR d.available IS TRUE) AS available
    FROM base_preset_release p
    LEFT JOIN preset_receiver x USING(scope_id,resource_id,version)
    LEFT JOIN received_status() d USING(scope_id,resource_id,version)
    UNION ALL SELECT * FROM mcp_release;

CREATE OR REPLACE VIEW agent_publication_state WITH (security_barrier=true) AS
    SELECT p.scope_id,p.agent_id,p.version,
           p.disabled_at IS NULL AND (
               (d.kind='external' AND (p.resource_id IS NULL OR EXISTS (
                   SELECT FROM mcp_release x WHERE (x.scope_id,x.resource_id,x.version)=
                      (p.scope_id,p.resource_id,p.version) AND x.available)))
               OR (b.resource_id IS NOT NULL AND b.revoked_at IS NULL
                   AND m.revoked_at IS NULL AND e.revoked_at IS NULL AND f.available IS TRUE)
           ) AS available
    FROM agent_publication p JOIN agent_draft d USING(scope_id,agent_id)
    JOIN membership a ON a.scope_id=p.scope_id JOIN workspace w USING(org_id,workspace_id)
    LEFT JOIN model_binding b ON (b.scope_id,b.resource_id,b.version)=(p.scope_id,p.resource_id,p.version)
    LEFT JOIN resource_version e ON (e.scope_id,e.resource_id,e.version)=(p.scope_id,p.resource_id,p.version)
    LEFT JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(p.scope_id,b.model_id,b.model_version)
    LEFT JOIN frozen_agent f ON (f.scope_id,f.resource_id,f.version)=(p.scope_id,p.resource_id,p.version)
    WHERE p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND a.enabled AND w.archived_at IS NULL;

CREATE OR REPLACE FUNCTION matching_executor(r bigint,vno integer) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM public.membership m JOIN public.queue_policy p USING(org_id,workspace_id)
        JOIN public.executor x USING(isolation)
        WHERE m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.enabled AND p.enabled AND public.executor_compatible(x,p)
          AND x.expires_at>clock_timestamp() AND x.agent_ready=EXISTS (
              SELECT FROM public.execution_binding b
              WHERE (b.scope_id,b.resource_id,b.version)=(m.scope_id,r,vno)
          )
    )
$$;

CREATE OR REPLACE VIEW scheduler_candidates AS
    SELECT scope_id,org_id,workspace_id,principal_id,task_id,
           CASE WHEN o.action='cancel' THEN e.occurred_at
                ELSE coalesce(t.due,t.ready_at) END AS eligible_at,
           o.action,
           (EXISTS (SELECT FROM model_binding b WHERE (b.scope_id,b.resource_id,b.version)=
                   (t.scope_id,t.resource_id,t.version))
            OR EXISTS (SELECT FROM mcp_expert x WHERE (x.scope_id,x.resource_id,x.version)=
                   (t.scope_id,t.resource_id,t.version))) AS requires_agent,
           t.state='running' AS recovering
    FROM task t
    JOIN scheduler_scope USING(scope_id)
    JOIN root_task r USING(scope_id,root_id,revision_no)
    JOIN attempt USING(scope_id,task_id,attempt_no)
    JOIN outbox o USING(scope_id,task_id,attempt_no)
    JOIN event e USING(scope_id,task_id,attempt_no,event_id)
    JOIN resource_version v USING(scope_id,resource_id,version)
    JOIN resource x USING(scope_id,resource_id)
    WHERE o.action_version='v1:' || r.revision_no || ':' || r.stop_epoch AND (
        (o.action='dispatch' AND e.kind='task.submitted' AND r.state='active'
         AND r.stop_epoch=t.stop_epoch AND x.kind='agent' AND v.revoked_at IS NULL
         AND ((t.state='ready' AND o.consumed_at IS NULL AND t.ready_at<=statement_timestamp())
           OR (t.state='running' AND o.consumed_at IS NOT NULL AND t.due<=statement_timestamp())))
        OR (o.action='cancel' AND e.kind='task.cancelled' AND o.consumed_at IS NULL
            AND t.state='cancelled' AND r.state='cancelled' AND r.stop_epoch-1=t.stop_epoch)
    );

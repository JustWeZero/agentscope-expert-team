-- Business intent authority is derived from a live, leased, writable external task.
-- The runner cannot choose a connection, credential, remote identity or query grant.
CREATE TABLE mcp_trace (
    scope_id bigint, task_id bigint, operation_id bigint NOT NULL UNIQUE REFERENCES intent(operation_id) ON DELETE CASCADE,
    root_id bigint NOT NULL, revision_no integer NOT NULL, conversation_id bigint NOT NULL,
    resource_id bigint NOT NULL, version integer NOT NULL, ref jsonb NOT NULL,
    credential_id bigint NOT NULL, credential_version integer NOT NULL,
    subject nonempty NOT NULL, endpoint_fingerprint nonempty NOT NULL, sources jsonb NOT NULL,
    PRIMARY KEY(scope_id,task_id),
    FOREIGN KEY(scope_id,task_id) REFERENCES task ON DELETE CASCADE,
    FOREIGN KEY(scope_id,resource_id,version) REFERENCES mcp_expert,
    FOREIGN KEY(credential_id,credential_version) REFERENCES mcp_credential
);
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_trace FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE mcp_trace ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON mcp_trace USING (
    EXISTS (SELECT FROM task t WHERE (t.scope_id,t.task_id)=(mcp_trace.scope_id,mcp_trace.task_id))
);

CREATE FUNCTION issue_mcp_intent(sid bigint,tid bigint,digest bytea,sources jsonb)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    t public.task;
    x public.mcp_expert;
    p public.mcp_publication;
    cid bigint;
    oid bigint;
    pin bigint;
    cap jsonb;
    identity_hash uuid;
    credential_hash uuid;
BEGIN
    t := public.lock_execution(sid,tid);
    IF t.task_id IS NULL OR sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint
        THEN RAISE NO_DATA_FOUND; END IF;
    SELECT * INTO STRICT x FROM public.mcp_expert WHERE (scope_id,resource_id,version)=(sid,t.resource_id,t.version)
        AND NOT simulated;
    SELECT * INTO STRICT p FROM public.mcp_publication
        WHERE (connection_id,version)=((x.ref->>'id')::bigint,(x.ref->>'version')::integer)
          AND public.lock_mcp_publication(connection_id,version);
    SELECT value INTO STRICT cap FROM jsonb_array_elements(p.draft->'capabilities')
        WHERE value->>'tool'=x.ref->>'tool';
    IF p.report->'tools'->(x.ref->>'tool')->>'read_only' IS DISTINCT FROM 'false'
       OR NOT EXISTS (SELECT FROM public.task_tool_policy q WHERE (q.scope_id,q.task_id)=(sid,tid)
          AND q.admitted AND NOT q.read_only AND (q.allowed_tools IS NULL OR x.ref->>'tool'=ANY(q.allowed_tools)))
       OR EXISTS (SELECT FROM jsonb_object_keys(sources) f WHERE NOT (cap->'fields' ? f))
       THEN RAISE NO_DATA_FOUND; END IF;
    SELECT conversation_id INTO STRICT cid FROM public.root_task
        WHERE (scope_id,root_id,revision_no)=(sid,t.root_id,t.revision_no) AND state='active';
    SELECT operation_id INTO oid FROM public.mcp_trace WHERE (scope_id,task_id)=(sid,tid);
    IF FOUND THEN
        PERFORM FROM public.intent WHERE operation_id=oid AND request_hash=digest AND revoked_at IS NULL;
        IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
        RETURN oid;
    END IF;
    INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'connection','mcp/'||p.connection_id)
        ON CONFLICT DO NOTHING;
    SELECT resource_id INTO STRICT pin FROM public.resource
        WHERE (scope_id,kind,name)=(sid,'connection','mcp/'||p.connection_id) FOR UPDATE;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,pin,p.version,sha256(convert_to(p.report::text,'UTF8')),gen_random_uuid())
        ON CONFLICT DO NOTHING;
    identity_hash := left(encode(sha256(convert_to(jsonb_build_array(
        p.report->'subject',p.report->'endpoint_fingerprint',x.ref->'tool')::text,'UTF8')),'hex'),32)::uuid;
    credential_hash := left(encode(sha256(convert_to(jsonb_build_array(
        p.draft->'credential_id',p.draft->'credential_version')::text,'UTF8')),'hex'),32)::uuid;
    INSERT INTO public.intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
        remote_identity_version,credential_version,query_ref)
        VALUES(sid,tid,gen_random_uuid(),digest,pin,p.version,identity_hash,credential_hash,
            CASE WHEN cap->>'query' IS NOT NULL THEN gen_random_uuid() END)
        RETURNING operation_id INTO oid;
    INSERT INTO public.mcp_trace VALUES(sid,tid,oid,t.root_id,t.revision_no,cid,t.resource_id,t.version,x.ref,
        (p.draft->>'credential_id')::bigint,(p.draft->>'credential_version')::integer,
        p.report->>'subject',p.report->>'endpoint_fingerprint',sources);
    RETURN oid;
END $$;
REVOKE ALL ON FUNCTION issue_mcp_intent(bigint,bigint,bytea,jsonb) FROM PUBLIC;

CREATE FUNCTION observe_mcp_operation(sid bigint,rid bigint,oid bigint,rev integer,observed text,receipt uuid)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF observed IS NULL OR observed NOT IN ('accepted','succeeded','failed','remote_cancelled')
        OR (observed='accepted') IS DISTINCT FROM (receipt IS NULL)
        OR receipt='00000000-0000-0000-0000-000000000000'::uuid THEN RETURN false; END IF;
    UPDATE public.operation o SET observation=observed,receipt_ref=receipt
        FROM public.mcp_trace h JOIN public.task t USING(scope_id,task_id,root_id,revision_no,resource_id,version)
        JOIN public.root_task r USING(scope_id,root_id,revision_no,conversation_id)
        JOIN public.membership m USING(scope_id)
        JOIN public.conversation c USING(scope_id,conversation_id)
        WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
          AND (h.scope_id,h.root_id,h.operation_id,h.revision_no)=(sid,rid,oid,rev)
          AND (o.scope_id,o.task_id,o.operation_id)=(sid,h.task_id,oid)
          AND o.queryable AND o.tracking='active' AND m.enabled AND c.trial_id IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint
          AND o.observation IN ('sending','unknown','accepted');
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION observe_mcp_operation(bigint,bigint,bigint,integer,text,uuid) FROM PUBLIC;

-- The HTTP role sees an opaque handoff reference, never the intent or receipt.
CREATE OR REPLACE VIEW operation_status WITH (security_barrier=true) AS
    SELECT o.scope_id,t.root_id,o.operation_id,o.observation,o.tracking,o.queryable,
           o.query_ref,o.marked_at,o.observed_at
    FROM operation o JOIN task t USING(scope_id,task_id)
    JOIN root_task r USING(scope_id,root_id)
    JOIN conversation c USING(scope_id,conversation_id)
    JOIN membership u USING(scope_id)
    WHERE u.enabled AND o.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND c.trial_id IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint AND o.observation<>'prepared';

CREATE OR REPLACE FUNCTION stop_operation_tracking(sid bigint,rid bigint,oid bigint) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    UPDATE public.operation o SET tracking='stopped'
      FROM public.task t JOIN public.root_task r USING(scope_id,root_id)
      JOIN public.conversation c USING(scope_id,conversation_id)
      JOIN public.membership u USING(scope_id)
     WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
       AND (o.scope_id,o.operation_id)=(sid,oid)
       AND (t.scope_id,t.task_id,t.root_id)=(sid,o.task_id,rid)
       AND u.enabled AND c.trial_id IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint AND o.tracking='active'
       AND o.observation IN ('sending','accepted','unknown')
$$;
REVOKE ALL ON FUNCTION stop_operation_tracking(bigint,bigint,bigint) FROM PUBLIC;

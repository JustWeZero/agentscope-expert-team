ALTER TABLE mcp_trace ADD COLUMN stop_marked_at timestamptz;
DROP TRIGGER fixed ON mcp_trace;
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_trace FOR EACH ROW EXECUTE FUNCTION fixed_fields('stop_marked_at');

CREATE FUNCTION mcp_action_allowed(sid bigint,rid bigint,oid bigint,rev integer,act text)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.mcp_trace h
        JOIN public.operation o USING(scope_id,task_id,operation_id)
        JOIN public.task t USING(scope_id,task_id,root_id,revision_no,resource_id,version)
        JOIN public.root_task r USING(scope_id,root_id,revision_no,conversation_id)
        JOIN public.conversation c USING(scope_id,conversation_id)
        JOIN public.mcp_release x USING(scope_id,resource_id,version)
        JOIN public.mcp_publication p ON (p.connection_id,p.version)=
            ((h.ref->>'id')::bigint,(h.ref->>'version')::integer)
        JOIN public.task_tool_policy q ON (q.scope_id,q.task_id)=(h.scope_id,h.task_id)
        CROSS JOIN LATERAL jsonb_array_elements(p.draft->'capabilities') cap
        WHERE (h.scope_id,h.root_id,h.operation_id,h.revision_no)=(sid,rid,oid,rev)
          AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
          AND c.trial_id IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint
          AND q.admitted AND NOT q.read_only AND (q.allowed_tools IS NULL OR h.ref->>'tool'=ANY(q.allowed_tools))
          AND x.available AND cap->>'tool'=h.ref->>'tool' AND cap->>act IS NOT NULL
          AND ((act='read' AND o.observation='succeeded') OR
              (act='stop' AND o.observation='accepted' AND o.tracking='active' AND h.stop_marked_at IS NULL))
          AND public.lock_mcp_publication(p.connection_id,p.version)
    )
$$;

CREATE FUNCTION mark_mcp_stop(sid bigint,rid bigint,oid bigint,rev integer)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM FROM public.operation WHERE (scope_id,operation_id)=(sid,oid)
        AND sid=nullif(current_setting('app.scope_id',true),'')::bigint FOR UPDATE;
    IF NOT FOUND OR NOT public.mcp_action_allowed(sid,rid,oid,rev,'stop') THEN RETURN false; END IF;
    UPDATE public.mcp_trace SET stop_marked_at=clock_timestamp()
        WHERE (scope_id,operation_id)=(sid,oid) AND stop_marked_at IS NULL;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION mark_mcp_stop(bigint,bigint,bigint,integer),
    mcp_action_allowed(bigint,bigint,bigint,integer,text) FROM PUBLIC;

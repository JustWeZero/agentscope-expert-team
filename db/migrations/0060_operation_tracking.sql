-- The HTTP role sees an opaque handoff reference, never the intent or receipt.
CREATE VIEW operation_status WITH (security_barrier=true) AS
    SELECT o.scope_id,t.root_id,o.operation_id,o.observation,o.tracking,o.queryable,
           o.query_ref,o.marked_at,o.observed_at
    FROM operation o JOIN task t USING(scope_id,task_id)
    JOIN root_task r USING(scope_id,root_id)
    JOIN conversation c USING(scope_id,conversation_id)
    JOIN membership u USING(scope_id)
    WHERE u.enabled AND o.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND c.trial_id IS NULL AND o.observation<>'prepared';

CREATE FUNCTION stop_operation_tracking(sid bigint,rid bigint,oid bigint) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    UPDATE public.operation o SET tracking='stopped'
      FROM public.task t JOIN public.root_task r USING(scope_id,root_id)
      JOIN public.conversation c USING(scope_id,conversation_id)
      JOIN public.membership u USING(scope_id)
     WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
       AND (o.scope_id,o.operation_id)=(sid,oid)
       AND (t.scope_id,t.task_id,t.root_id)=(sid,o.task_id,rid)
       AND u.enabled AND c.trial_id IS NULL AND o.tracking='active'
       AND o.observation IN ('sending','accepted','unknown')
$$;
REVOKE ALL ON FUNCTION stop_operation_tracking(bigint,bigint,bigint) FROM PUBLIC;

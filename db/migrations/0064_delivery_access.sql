-- A composite answer is readable only while each pinned source remains usable.
-- Checking the dependencies here covers results, history, search and replay.
CREATE FUNCTION current_team_sources(sid bigint, tid bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT sid=nullif(current_setting('app.scope_id',true),'')::bigint AND NOT EXISTS(
        SELECT FROM public.team_delivery d CROSS JOIN LATERAL jsonb_array_elements(d.sources) x
        WHERE (d.scope_id,d.task_id)=(sid,tid) AND NOT EXISTS(
            SELECT FROM public.task t
            JOIN public.preset_release p USING(scope_id,resource_id,version)
            JOIN public.expert_output o USING(scope_id,task_id,attempt_no)
            WHERE (t.scope_id,t.root_id,t.task_id,t.attempt_no,t.revision_no,o.event_id)=
                (sid,(x->>'root_id')::bigint,(x->>'task_id')::bigint,(x->>'attempt_no')::int,
                    (x->>'revision_no')::int,(x->>'ref')::bigint)
              AND t.state='done' AND p.available AND o.final_request_id IS NOT NULL
              AND public.goal_task_valid(sid,t.task_id)
              AND NOT EXISTS (
                  SELECT FROM jsonb_array_elements(x->'files') f
                  WHERE NOT EXISTS (
                      SELECT FROM public.result_files w
                      WHERE (w.scope_id,w.root_id,w.task_id,w.attempt_no,w.file_id,w.version)=
                        (sid,t.root_id,t.task_id,t.attempt_no,(f->>'file_id')::bigint,(f->>'version')::int)
                  )
              )
        )
    )
$$;
REVOKE ALL ON FUNCTION current_team_sources(bigint,bigint) FROM PUBLIC;
CREATE INDEX delivery_by_supervisor ON team_delivery(scope_id,task_id);
CREATE POLICY composite_access ON expert_output AS RESTRICTIVE FOR SELECT
    USING (body IS NULL OR current_team_sources(scope_id,task_id));

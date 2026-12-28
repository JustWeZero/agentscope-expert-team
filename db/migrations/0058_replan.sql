ALTER TABLE delegation_step ADD COLUMN reason nonempty;
CREATE TABLE selected_input (
    scope_id bigint,
    target_id bigint,
    field_name nonempty,
    source_id bigint NOT NULL,
    source_attempt integer NOT NULL,
    artifact_id bigint NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK(version=1),
    pointer text NOT NULL,
    PRIMARY KEY(scope_id,target_id,field_name),
    FOREIGN KEY(scope_id,target_id) REFERENCES delegation_step ON DELETE CASCADE,
    FOREIGN KEY(scope_id,source_id,target_id) REFERENCES task_barrier ON DELETE CASCADE,
    FOREIGN KEY(scope_id,source_id,source_attempt,artifact_id) REFERENCES expert_output ON DELETE CASCADE
);
ALTER TABLE selected_input ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON selected_input USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON selected_input FOR EACH ROW EXECUTE FUNCTION fixed_fields();

-- The existing call and output guards also protect descendants of a withdrawn source.
CREATE OR REPLACE FUNCTION goal_task_valid(sid bigint,tid bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH RECURSIVE ancestors(id) AS (
        SELECT tid
        UNION
        SELECT b.source_id FROM public.task_barrier b JOIN ancestors a ON b.target_id=a.id
        WHERE b.scope_id=sid
    )
    SELECT NOT EXISTS (
        SELECT FROM public.task t JOIN public.goal_origin g USING(scope_id,root_id)
        WHERE (t.scope_id,t.task_id)=(sid,tid) AND NOT public.goal_valid(sid,t.root_id)
    ) AND NOT EXISTS (
        SELECT FROM ancestors a JOIN public.selected_input i ON (i.scope_id,i.target_id)=(sid,a.id)
        JOIN public.task t ON (t.scope_id,t.task_id)=(sid,i.source_id)
        LEFT JOIN public.preset_release p ON (p.scope_id,p.resource_id,p.version)=(sid,t.resource_id,t.version)
        WHERE t.attempt_no<>i.source_attempt OR t.state<>'done' OR p.available IS NOT TRUE
           OR EXISTS (SELECT FROM public.delegation_step n
                      WHERE (n.scope_id,n.replaces,n.replaced_attempt)=(sid,i.source_id,i.source_attempt))
    )
$$;

CREATE VIEW replan_branches WITH (security_barrier=true) AS
    SELECT t.scope_id,t.root_id,t.revision_no,t.task_id,t.attempt_no,t.state,
           p.definition#>'{team,common_conditions}' AS common_conditions,
           CASE WHEN b.available AND goal_task_valid(t.scope_id,t.task_id) THEN s.inputs END AS inputs,
           (cardinality(s.writes)>0
            OR EXISTS (SELECT FROM intent i WHERE (i.scope_id,i.task_id)=(t.scope_id,t.task_id))
            OR EXISTS (SELECT FROM work_version w WHERE (w.scope_id,w.writer_task)=(t.scope_id,t.task_id))
            OR EXISTS (SELECT FROM tool_call c JOIN native_binding n
                         ON (n.scope_id,n.tool_id,n.tool_version)=(c.scope_id,c.source_id,c.source_version)
                       WHERE (c.scope_id,c.task_id)=(t.scope_id,t.task_id)
                         AND c.started_at IS NOT NULL AND n.name='remember')) AS has_writes,
           CASE WHEN t.attempt_no>1 THEN 'retry'
                WHEN EXISTS (SELECT FROM selected_input i WHERE (i.scope_id,i.target_id)=(t.scope_id,t.task_id))
                  THEN 'evidence'
                WHEN s.replaces IS NOT NULL THEN 'replace'
                WHEN s.reason IS NOT NULL THEN 'instruction' ELSE 'initial' END AS action,
           s.reason,
           CASE WHEN b.available AND goal_task_valid(t.scope_id,t.task_id) THEN o.body END AS answer
    FROM delegation_step s JOIN task t USING(scope_id,root_id,revision_no,task_id)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN membership m USING(scope_id)
    JOIN delegated_tools d ON (d.scope_id,d.target_id)=(s.scope_id,s.task_id)
    JOIN supervisor_plan p ON (p.scope_id,p.task_id)=(d.scope_id,d.source_id)
    LEFT JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version)
    LEFT JOIN expert_output o ON (o.scope_id,o.task_id,o.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
      AND o.final_request_id IS NOT NULL AND o.body IS NOT NULL AND t.state='done'
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND m.enabled
      AND NOT EXISTS (SELECT FROM delegation_step n
                      WHERE (n.scope_id,n.replaces,n.replaced_attempt)=(t.scope_id,t.task_id,t.attempt_no));

CREATE VIEW replan_links WITH (security_barrier=true) AS
    SELECT e.scope_id,e.root_id,e.revision_no,e.source_id,b.source_attempt,e.target_id
    FROM task_barrier b JOIN task_edge e USING(scope_id,source_id,target_id,kind)
    JOIN membership m USING(scope_id)
    WHERE e.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND m.enabled;

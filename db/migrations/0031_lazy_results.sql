ALTER TABLE capability_dispatch
    ADD COLUMN target_id bigint,
    ADD COLUMN target_version integer,
    ADD CHECK ((target_id IS NULL)=(target_version IS NULL)),
    ADD FOREIGN KEY (scope_id,target_id,target_version) REFERENCES capability_tool_source(scope_id,source_id,source_version);

CREATE OR REPLACE VIEW result_scope WITH (security_barrier=true) AS
    SELECT t.scope_id,t.task_id,t.root_id,t.attempt_no,t.revision_no,x.call_id,
           u.name,u.ref,u.version,u.detail,u.structured,u.error,u.content,
           greatest(0,round(extract(epoch FROM x.finished_at-x.started_at)*1000))::bigint AS elapsed_ms
    FROM tool_result u JOIN tool_call x USING(scope_id,task_id,call_id)
    JOIN task t USING(scope_id,task_id,attempt_no)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN membership m USING(scope_id)
    JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version)
    JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=
         (x.scope_id,x.source_id,x.source_version)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND b.available AND x.finished_at IS NOT NULL AND v.revoked_at IS NULL
      AND (t.state IN ('done','waiting','failed') OR (t.state='running' AND t.due>clock_timestamp()))
      AND (EXISTS (SELECT FROM preset_tool p WHERE
             (p.scope_id,p.resource_id,p.version,p.tool_id,p.tool_version)=
             (t.scope_id,t.resource_id,t.version,x.source_id,x.source_version)
             AND p.revoked_at IS NULL)
        OR EXISTS (
            SELECT FROM native_binding n
            WHERE (n.scope_id,n.resource_id,n.version,n.tool_id,n.tool_version)=
                  (t.scope_id,t.resource_id,t.version,x.source_id,x.source_version)
              AND n.revoked_at IS NULL
        )
        OR EXISTS (
            SELECT FROM capability_tool_source s
            JOIN capability_release cr USING(scope_id,package_id,version)
            JOIN capability_package cp USING(scope_id,package_id)
            JOIN capability_expert_pin pin USING(scope_id)
            JOIN resource_version actual ON (actual.scope_id,actual.resource_id,actual.version)=
                (s.scope_id,s.source_id,s.source_version)
            WHERE s.scope_id=t.scope_id AND actual.revoked_at IS NULL
              AND ((s.source_id,s.source_version)=(x.source_id,x.source_version) OR EXISTS (
                SELECT FROM capability_dispatch d
                JOIN capability_expert_control c ON (c.scope_id,c.expert_id,c.expert_version)=
                    (d.scope_id,t.resource_id,t.version)
                WHERE (d.scope_id,d.task_id,d.call_id)=(x.scope_id,x.task_id,x.call_id)
                  AND (c.source_id,c.source_version)=(x.source_id,x.source_version)
                  AND (d.target_id,d.target_version)=(s.source_id,s.source_version)
                  AND d.fingerprint=x.input_hash AND d.result IS NOT NULL
              ))
              AND cp.enabled AND cp.removed_at IS NULL AND cp.active_version=s.version AND NOT cr.drifted
              AND (pin.expert_id,pin.expert_version)=(t.resource_id,t.version)
              AND pin.tool_refs @> jsonb_build_array(jsonb_build_object(
                    'package_id',s.package_id::text,'version',s.version,'name',s.name,
                    'fingerprint',encode(actual.content_hash,'hex')))
        ));

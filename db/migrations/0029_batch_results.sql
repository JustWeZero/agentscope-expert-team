-- Store only the approved public projection. An immutable reference belongs
-- to the attempt which earned it, and disappears with its tool call.
CREATE TABLE tool_result (
    scope_id bigint,
    task_id bigint,
    call_id nonempty,
    ref uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    version integer NOT NULL DEFAULT 1 CHECK(version>0),
    name text NOT NULL CHECK(name ~ '^[A-Za-z0-9_-]{1,64}$'),
    error text CHECK(error IN ('not_found','invalid_arguments','tool_error','unavailable','denied')),
    detail text CHECK(length(detail)<=1024),
    structured jsonb CHECK(jsonb_typeof(structured)='object' AND octet_length(structured::text)<=16384),
    content text CHECK(length(content)<=1000000),
    PRIMARY KEY(scope_id,task_id,call_id),
    FOREIGN KEY(scope_id,task_id,call_id) REFERENCES tool_call ON DELETE CASCADE,
    CHECK(error IS NULL OR (content IS NULL AND structured IS NULL))
);
ALTER TABLE tool_result ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON tool_result USING(scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON tool_result FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE VIEW result_scope WITH (security_barrier=true) AS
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
            WHERE (s.scope_id,s.source_id,s.source_version)=(t.scope_id,x.source_id,x.source_version)
              AND cp.enabled AND cp.removed_at IS NULL AND cp.active_version=s.version AND NOT cr.drifted
              AND (pin.expert_id,pin.expert_version)=(t.resource_id,t.version)
              AND pin.tool_refs @> jsonb_build_array(jsonb_build_object(
                    'package_id',s.package_id::text,'version',s.version,'name',s.name,
                    'fingerprint',encode(v.content_hash,'hex')))
        ));

CREATE VIEW result_activity WITH (security_barrier=true) AS
    SELECT scope_id,task_id,call_id,name,elapsed_ms,
           jsonb_build_object('detail',detail,'structured',structured,'error',error,
                'status',CASE WHEN error IS NULL THEN 'ok' ELSE 'error' END,
                'truncated',content IS NOT NULL,
                'result_ref',CASE WHEN content IS NOT NULL THEN jsonb_build_object(
                    'root_id',root_id::text,'task_id',task_id::text,'attempt_no',attempt_no,
                    'revision_no',revision_no,'ref',ref::text,'version',version) END) AS projection
    FROM result_scope;

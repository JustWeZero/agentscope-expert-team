ALTER TABLE native_memory
    ADD COLUMN source_root bigint,
    ADD COLUMN source_event bigint,
    ADD COLUMN source_version integer,
    ADD CHECK (num_nonnulls(source_root, source_event, source_version) IN (0,3)),
    ADD FOREIGN KEY (scope_id,source_root) REFERENCES root_task ON DELETE CASCADE;
CREATE INDEX memory_source ON native_memory(scope_id,source_root) WHERE source_root IS NOT NULL;
CREATE TRIGGER memory_origin BEFORE UPDATE ON native_memory
    FOR EACH ROW EXECUTE FUNCTION fixed_fields('body','version');

CREATE TABLE memory_receipt (
    scope_id bigint,
    root_id bigint NOT NULL,
    key_hash digest256,
    request_hash digest256 NOT NULL,
    version integer NOT NULL CHECK (version>0),
    PRIMARY KEY (scope_id,key_hash),
    FOREIGN KEY (scope_id,root_id) REFERENCES root_task ON DELETE CASCADE
);
ALTER TABLE memory_receipt ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON memory_receipt USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

CREATE VIEW memory_access WITH (security_barrier=true) AS
    SELECT i.scope_id,r.root_id,i.instance_id,i.resource_id,i.version,p.name,
        coalesce(array_agg(n.name::text) FILTER (WHERE v.resource_id IS NOT NULL),'{}') AS tools
    FROM chat_instance i JOIN root_task r USING(scope_id,instance_id,conversation_id)
    JOIN conversation c USING(scope_id,conversation_id)
    JOIN preset_release p USING(scope_id,resource_id,version)
    LEFT JOIN native_binding n ON (n.scope_id,n.resource_id,n.version)=(i.scope_id,i.resource_id,i.version)
        AND n.revoked_at IS NULL AND n.name IN ('remember','recall','history','search_memory','instance_history')
    LEFT JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=(n.scope_id,n.tool_id,n.tool_version)
        AND v.revoked_at IS NULL
    WHERE i.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND c.trial_id IS NULL AND p.available
    GROUP BY i.scope_id,r.root_id,i.instance_id,i.resource_id,i.version,p.name;

CREATE VIEW memory_records WITH (security_barrier=true) AS
    SELECT m.scope_id,m.resource_id,m.name,m.body,m.version,m.source_root,m.source_event,m.source_version
    FROM native_memory m
    WHERE m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND (m.source_root IS NULL OR EXISTS (
        SELECT FROM event e JOIN task t USING(scope_id,task_id,attempt_no)
        JOIN root_task r USING(scope_id,root_id)
        JOIN conversation c USING(scope_id,conversation_id)
        JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
        WHERE (e.scope_id,e.event_id,t.root_id,t.resource_id)=(m.scope_id,m.source_event,m.source_root,m.resource_id)
        AND p.available AND c.trial_id IS NULL AND (
          (e.kind='task.done' AND m.source_version=1 AND EXISTS (
            SELECT FROM expert_output o WHERE (o.scope_id,o.task_id,o.attempt_no,o.event_id)=
                (e.scope_id,e.task_id,e.attempt_no,e.event_id)))
          OR (e.kind='tool.finished' AND EXISTS (
            SELECT FROM result_scope x WHERE (x.scope_id,x.task_id,x.attempt_no,x.call_id)=
                (e.scope_id,e.task_id,e.attempt_no,e.call_id) AND coalesce(x.version,1)=m.source_version AND x.error IS NULL))
        )
      ));

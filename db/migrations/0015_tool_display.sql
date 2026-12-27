-- Only the adapter's explicitly displayable scalar or a public status. Raw
-- receipts remain in checkpoints. Older calls have no displayable payload.
CREATE TABLE tool_display (
    scope_id bigint,
    task_id bigint,
    call_id nonempty,
    field_name text CHECK (field_name ~ '^[A-Za-z0-9_-]{1,64}$'),
    display_value text CHECK (length(display_value) BETWEEN 1 AND 32000),
    error text CHECK (error IN ('not_found','invalid_arguments')),
    PRIMARY KEY (scope_id,task_id,call_id),
    FOREIGN KEY (scope_id,task_id,call_id) REFERENCES tool_call ON DELETE CASCADE,
    CHECK ((display_value IS NULL) <> (error IS NULL)),
    CHECK (field_name IS NOT NULL OR error='invalid_arguments' AND error IS NOT NULL)
);
ALTER TABLE tool_display ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON tool_display USING
    (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON tool_display FOR EACH ROW EXECUTE FUNCTION fixed_fields();

-- Events are addressed by their public cursor. Neither the task role nor
-- reconnecting clients need read access to the ledger or the record source.
CREATE VIEW tool_activity WITH (security_barrier=true) AS
SELECT e.scope_id,e.task_id,e.attempt_no,e.event_id,
       coalesce(e.step_no,m.step_no) AS step_no,m.purpose,
       src.definition->>'name' AS name,
       CASE WHEN src.definition->'display_fields' ? d.field_name THEN d.field_name END AS field_name,
       CASE WHEN e.kind='tool.finished' AND src.definition->'display_fields' ? d.field_name
            THEN d.display_value END AS display_value,
       CASE WHEN e.kind='tool.finished' THEN d.error END AS error,
       CASE WHEN e.kind='tool.finished' THEN
           greatest(0,round(extract(epoch FROM x.finished_at-x.started_at)*1000))::bigint END AS elapsed_ms
FROM event e
JOIN membership u USING(scope_id)
JOIN task t USING(scope_id,task_id,attempt_no,lease_epoch)
JOIN preset_release b USING(scope_id,resource_id,version)
LEFT JOIN checkpoint c ON (c.scope_id,c.task_id,c.attempt_no,c.event_id)=
    (e.scope_id,e.task_id,e.attempt_no,e.event_id) AND c.call_path='root'
LEFT JOIN model_call m ON m.request_id=c.request_id
LEFT JOIN tool_call x ON (x.scope_id,x.task_id,x.attempt_no)=(e.scope_id,e.task_id,e.attempt_no)
    AND (x.call_id=e.call_id OR x.request_id=c.request_id)
LEFT JOIN preset_tool p ON (p.scope_id,p.resource_id,p.version,p.tool_id,p.tool_version)=
    (t.scope_id,t.resource_id,t.version,x.source_id,x.source_version)
LEFT JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=(p.scope_id,p.tool_id,p.tool_version)
LEFT JOIN read_source src ON (src.scope_id,src.resource_id,src.version)=(v.scope_id,v.resource_id,v.version)
LEFT JOIN tool_display d ON (d.scope_id,d.task_id,d.call_id)=(x.scope_id,x.task_id,x.call_id)
WHERE e.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
  AND u.enabled AND b.available AND p.revoked_at IS NULL AND v.revoked_at IS NULL
  AND (t.state IN ('done','waiting','failed') OR (t.state='running' AND t.due>clock_timestamp()))
  AND (e.kind IN ('tool.started','tool.finished','expert.intermediate') OR
       (e.kind='step.completed' AND m.request_id IS NOT NULL))
  AND (x.call_id IS NULL OR src.resource_id IS NOT NULL)
  AND EXISTS (SELECT FROM tool_call a WHERE
      (a.scope_id,a.task_id,a.attempt_no)=(e.scope_id,e.task_id,e.attempt_no));

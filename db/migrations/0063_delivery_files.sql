-- Preserve the difference between reading a version and producing one.
CREATE VIEW result_files WITH (security_barrier=true) AS
    WITH authored AS (
        SELECT v.scope_id,v.root_id,v.file_id,v.version,v.writer_task AS task_id,c.attempt_no,v.merged_into
        FROM work_version v JOIN tool_call c
          ON (c.scope_id,c.task_id,c.call_id)=(v.scope_id,v.writer_task,v.call_id)
        JOIN membership u ON u.scope_id=v.scope_id
        JOIN work_authors a ON (a.scope_id,a.root_id,a.task_id)=(v.scope_id,v.root_id,v.writer_task)
        WHERE v.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND u.enabled AND a.editable AND c.finished_at IS NOT NULL AND c.consumed_by IS NOT NULL
    )
    SELECT scope_id,root_id,file_id,version,task_id,attempt_no FROM work_deliveries WHERE recipient='model'
    UNION
    SELECT scope_id,root_id,file_id,version,task_id,attempt_no FROM authored
    UNION
    -- An explicit conflict resolution incorporates both contributors. A normal
    -- later edit is never substituted for the version used by the attempt.
    SELECT a.scope_id,a.root_id,a.file_id,m.version,a.task_id,a.attempt_no
    FROM authored a JOIN work_version m USING(scope_id,root_id,file_id)
    WHERE m.version=a.merged_into OR (m.base_version=a.version AND EXISTS(
        SELECT FROM work_version b WHERE (b.scope_id,b.root_id,b.file_id,b.merged_into)=
        (m.scope_id,m.root_id,m.file_id,m.version)));

CREATE OR REPLACE VIEW goal_material WITH (security_barrier=true) AS
    SELECT i.*,p.name AS producer,x.name AS tool,o.body,x.content,x.structured,
           f.name,f.mime,v.object_key,v.digest,v.size_bytes
    FROM goal_input i JOIN task t ON (t.scope_id,t.root_id,t.revision_no,t.task_id,t.attempt_no)=
         (i.scope_id,i.source_root_id,i.source_revision_no,i.task_id,i.attempt_no)
    JOIN root_task r ON (r.scope_id,r.root_id,r.revision_no)=(t.scope_id,t.root_id,t.revision_no)
    JOIN root_task n ON (n.scope_id,n.root_id,n.conversation_id)=(i.scope_id,i.root_id,r.conversation_id)
    JOIN conversation c ON (c.scope_id,c.conversation_id)=(n.scope_id,n.conversation_id)
    JOIN membership m ON m.scope_id=i.scope_id
    JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
    JOIN event e ON (e.scope_id,e.task_id,e.attempt_no,e.event_id)=(i.scope_id,i.task_id,i.attempt_no,i.artifact_id)
    LEFT JOIN expert_output o ON e.kind='task.done' AND i.version=1 AND
        (o.scope_id,o.task_id,o.attempt_no,o.event_id)=(e.scope_id,e.task_id,e.attempt_no,e.event_id)
    LEFT JOIN result_scope x ON e.kind='tool.finished' AND
        (x.scope_id,x.root_id,x.task_id,x.attempt_no,x.call_id,x.version)=
        (t.scope_id,t.root_id,e.task_id,e.attempt_no,e.call_id,i.version)
    LEFT JOIN work_file f ON (f.scope_id,f.root_id,f.file_id)=(i.scope_id,i.source_root_id,i.file_id)
    LEFT JOIN work_version v ON (v.scope_id,v.root_id,v.file_id,v.version)=
        (i.scope_id,i.source_root_id,i.file_id,i.file_version)
    WHERE i.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND c.trial_id IS NULL AND p.available AND t.state='done'
      AND r.state IN ('done','partial','failed','cancelled')
      AND (o.body IS NOT NULL OR (x.error IS NULL AND (x.content IS NOT NULL OR x.structured IS NOT NULL)))
      AND (i.file_id IS NULL OR (o.body IS NOT NULL AND NOT v.conflict AND EXISTS (
          SELECT FROM result_files d WHERE
          (d.scope_id,d.root_id,d.file_id,d.version,d.task_id,d.attempt_no)=
          (i.scope_id,i.source_root_id,i.file_id,i.file_version,i.task_id,i.attempt_no)
      ) AND (v.writer_task IS NULL OR EXISTS (SELECT FROM work_authors a WHERE a.editable AND
          (a.scope_id,a.root_id,a.task_id)=(v.scope_id,v.root_id,v.writer_task)))));

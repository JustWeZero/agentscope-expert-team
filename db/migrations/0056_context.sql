CREATE VIEW visible_exchange WITH (security_invoker=true,security_barrier=true) AS
    SELECT r.scope_id,r.conversation_id,r.instance_id,r.root_id,r.revision_no,
           t.resource_id,t.version,v.message,o.body AS answer
    FROM conversation c
    JOIN root_task r USING(scope_id,conversation_id)
    JOIN revision v USING(scope_id,root_id,revision_no)
    JOIN task t USING(scope_id,root_id,revision_no)
    JOIN event e USING(scope_id,task_id,attempt_no,lease_epoch)
    JOIN expert_output o USING(scope_id,task_id,attempt_no,event_id)
    WHERE c.trial_id IS NULL AND r.state='done' AND t.state='done'
      AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
          (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
      AND e.kind='task.done' AND v.message IS NOT NULL AND o.body IS NOT NULL;

-- A generation claims the successor of the version it read. Two writers
-- cannot publish different summaries of the same input version.
CREATE TABLE instance_digest (
    scope_id bigint,
    instance_id bigint,
    generation bigint CHECK (generation>0),
    through_root bigint NOT NULL,
    source_hash digest256 NOT NULL,
    body text NOT NULL CHECK (octet_length(body) BETWEEN 1 AND 128000),
    saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(scope_id,instance_id,generation),
    FOREIGN KEY(scope_id,instance_id) REFERENCES chat_instance ON DELETE CASCADE,
    FOREIGN KEY(scope_id,through_root) REFERENCES root_task ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON instance_digest FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE instance_digest ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON instance_digest USING (
    EXISTS (SELECT FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
            WHERE (r.scope_id,r.instance_id,r.root_id) =
                  (instance_digest.scope_id,instance_digest.instance_id,instance_digest.through_root)
              AND r.state='done' AND c.trial_id IS NULL)
);

ALTER TABLE revision ADD COLUMN effort text NOT NULL DEFAULT 'default'
    CHECK (effort IN ('default','off','low','medium','high'));

-- Direct turns have a single generation at step 1. Expose neither provider
-- identifiers nor other attempts' usage to the conversation API.
CREATE VIEW turn_stats WITH (security_barrier=true) AS
    SELECT c.scope_id,c.task_id,c.attempt_no,c.lease_epoch,
           greatest(0,round(extract(epoch FROM c.finished_at-c.started_at)*1000))::bigint AS elapsed_ms,
           c.input_tokens,c.output_tokens
    FROM model_call c
    JOIN membership u USING(scope_id)
    JOIN task t USING(scope_id,task_id,attempt_no,lease_epoch)
    WHERE c.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND u.enabled AND c.step_no=1 AND c.finished_at IS NOT NULL;

ALTER TABLE model_binding ADD COLUMN context_limit integer CHECK (context_limit >= 1024);

CREATE VIEW context_capacity WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,b.context_limit
    FROM model_binding b JOIN membership u USING(scope_id)
    WHERE u.enabled AND b.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

-- A summary becomes reusable only in the same transaction as the final answer.
CREATE TABLE context_summary (
    scope_id bigint,
    root_id bigint,
    through_root bigint NOT NULL CHECK (through_root<root_id),
    body text NOT NULL CHECK (octet_length(body) BETWEEN 1 AND 128000),
    PRIMARY KEY(scope_id,root_id),
    FOREIGN KEY(scope_id,root_id) REFERENCES root_task ON DELETE CASCADE,
    FOREIGN KEY(scope_id,through_root) REFERENCES root_task ON DELETE CASCADE
);
ALTER TABLE context_summary ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON context_summary USING
    (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

CREATE VIEW context_calls WITH (security_barrier=true) AS
    SELECT r.scope_id,r.conversation_id,r.root_id,c.step_no,
           c.input_tokens+c.output_tokens AS tokens,
           (r.state='done' AND c.outcome='completed' AND c.step_no=1) AS answer,
           (c.outcome='sending' AND r.state='active' AND c.step_no>1) AS compressing,
           (c.step_no=1 AND summary.root_id IS NOT NULL) AS compressed,
           (c.input_tokens IS NULL AND (c.outcome<>'sending' OR r.state<>'active')) AS missing
    FROM model_call c
    JOIN membership u USING(scope_id)
    JOIN task t USING(scope_id,task_id,attempt_no,lease_epoch)
    JOIN root_task r USING(scope_id,root_id,revision_no)
    LEFT JOIN context_summary summary USING(scope_id,root_id)
    WHERE c.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND u.enabled;

ALTER TABLE expert_output DROP CONSTRAINT expert_output_failure_check;
ALTER TABLE expert_output ADD CHECK (failure IN ('model_unavailable','model_unknown','model_incomplete','storage_unavailable',
    'sandbox_unavailable','invalid_candidate','tool_denied','authorization_changed','context_full','summary_failed'));

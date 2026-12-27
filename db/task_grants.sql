GRANT USAGE ON SCHEMA public TO aet_tasks;
GRANT SELECT ON membership, resource, resource_version, conversation, root_task,
    revision, task, attempt, event, outbox, receipt TO aet_tasks;
GRANT UPDATE (scope_id) ON membership, resource_version, conversation TO aet_tasks;
GRANT INSERT ON conversation, root_task, revision, task, attempt, outbox, receipt TO aet_tasks;
REVOKE INSERT ON event FROM aet_tasks;
GRANT INSERT(scope_id,task_id,attempt_no,kind) ON event TO aet_tasks;
GRANT UPDATE (state, stop_epoch) ON root_task TO aet_tasks;
GRANT UPDATE (state, holder, claimed_at, due) ON task TO aet_tasks;
GRANT UPDATE (consumed_at) ON outbox TO aet_tasks;
GRANT EXECUTE ON FUNCTION admission_status() TO aet_tasks;
GRANT SELECT ON expert_output, preset_release TO aet_tasks;
GRANT EXECUTE ON FUNCTION matching_executor(bigint,integer) TO aet_tasks;
GRANT SELECT ON turn_stats TO aet_tasks;
GRANT UPDATE (title) ON conversation TO aet_tasks;
GRANT EXECUTE ON FUNCTION erase_conversation(bigint,bigint) TO aet_tasks;

GRANT SELECT ON context_capacity, context_calls TO aet_tasks;

-- 0015
GRANT SELECT ON tool_activity TO aet_tasks;

GRANT SELECT ON pending_writes,question TO aet_tasks;
GRANT UPDATE(answer,closed_at) ON question TO aet_tasks;
GRANT SELECT ON result_scope,result_activity TO aet_tasks;
GRANT EXECUTE ON FUNCTION received_status() TO aet_tasks;

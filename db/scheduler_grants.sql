GRANT USAGE ON SCHEMA public TO aet_scheduler;
GRANT SELECT ON scheduler_scope, scheduler_candidates, active_leases,
    scheduler_queue_status, scheduler_dispatch_timing,
    membership, resource, resource_version, root_task, task, attempt, event, outbox,
    queue_policy TO aet_scheduler;
GRANT SELECT (scope_id, root_id, revision_no) ON revision TO aet_scheduler;
GRANT SELECT (scope_id, conversation_id, trial_id) ON conversation TO aet_scheduler;
GRANT UPDATE (scope_id) ON membership, resource_version TO aet_scheduler;
GRANT UPDATE (org_id) ON queue_policy TO aet_scheduler;
GRANT SELECT, INSERT, DELETE, UPDATE (expires_at) ON executor TO aet_scheduler;
GRANT UPDATE (state) ON root_task TO aet_scheduler;
GRANT UPDATE (state, holder, lease_epoch, lease_duration, claimed_at, due) ON task TO aet_scheduler;
GRANT UPDATE (consumed_at) ON outbox TO aet_scheduler;
GRANT INSERT (scope_id, task_id, attempt_no, kind, lease_epoch, dispatch_eligible_at) ON event TO aet_scheduler;
GRANT EXECUTE ON FUNCTION executor_compatible(executor,queue_policy) TO aet_scheduler;
GRANT EXECUTE ON FUNCTION trial_task_visible(bigint,bigint) TO aet_scheduler;
GRANT SELECT (scope_id, resource_id, version) ON model_binding TO aet_scheduler;
GRANT SELECT (scope_id, task_id) ON step TO aet_scheduler;
GRANT EXECUTE ON FUNCTION team_clock_status(bigint,bigint),team_expire(bigint,bigint) TO aet_scheduler;
GRANT SELECT ON team_expiry_candidates TO aet_scheduler;
GRANT SELECT ON execution_binding TO aet_scheduler;
GRANT SELECT(scope_id,resource_id,version) ON mcp_expert TO aet_scheduler;
GRANT EXECUTE ON FUNCTION scan_execution_waits(integer) TO aet_scheduler;

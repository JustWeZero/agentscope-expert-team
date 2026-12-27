-- The private dispatch process never receives this role's credentials.
GRANT aet_scheduler TO aet_runner;
GRANT SELECT (message,input_hash,effort) ON revision TO aet_runner;
GRANT SELECT, INSERT ON expert_output TO aet_runner;
GRANT SELECT ON turn_stats, preset_release TO aet_runner;

GRANT SELECT, INSERT ON context_summary TO aet_runner;

-- 0014. No write privilege on the catalogue or the records being queried.
GRANT SELECT,UPDATE(scope_id) ON preset_tool TO aet_runner;
GRANT SELECT ON read_source,read_record TO aet_runner;
GRANT SELECT,INSERT(scope_id,task_id,max_steps,active_ms),UPDATE(used) ON execution_budget TO aet_runner;
GRANT SELECT,INSERT,UPDATE(started_at,finished_at,result_hash,consumed_by,wait_version) ON tool_call TO aet_runner;
GRANT INSERT(step_no,remaining_steps,remaining_ms,call_id,ordinal) ON event TO aet_runner;

-- 0015
GRANT INSERT ON tool_display TO aet_runner;

-- 0017
GRANT UPDATE(writer_epoch) ON tool_call TO aet_runner;

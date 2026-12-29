-- The private dispatch process never receives this role's credentials.
GRANT aet_scheduler TO aet_runner;
GRANT SELECT (message,input_hash,effort) ON revision TO aet_runner;
GRANT SELECT, INSERT ON expert_output TO aet_runner;
GRANT SELECT ON turn_stats, preset_release TO aet_runner;

GRANT SELECT, INSERT ON context_summary TO aet_runner;
GRANT SELECT ON visible_exchange TO aet_runner;
GRANT SELECT, INSERT ON instance_digest TO aet_runner;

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

-- P1-21 trusted variable redemption. The identity role cannot select ciphertext.
GRANT SELECT, UPDATE (variable_id) ON runtime_variable TO aet_runner;
GRANT SELECT ON runtime_variable_grant TO aet_runner;
GRANT SELECT, INSERT (scope_id,task_id,call_id,lease_epoch,name,host,variable_id,version),
    UPDATE (redemptions) ON runtime_variable_reference TO aet_runner;
-- Runtime variable policies also check the organization role of the active member.
GRANT SELECT (org_id,principal_id,is_owner,is_admin) ON principal TO aet_runner;
GRANT SELECT ON space_reference,space_release TO aet_runner;
GRANT EXECUTE ON FUNCTION in_space(bigint,bigint,boolean),space_model_secret(bigint) TO aet_runner;
GRANT SELECT, UPDATE(scope_id) ON native_binding TO aet_runner;
GRANT SELECT,INSERT,UPDATE(body,version) ON native_memory TO aet_runner;
GRANT SELECT,INSERT ON native_question TO aet_runner;
GRANT SELECT, INSERT(scope_id,root_id,revision_no,task_id,attempt_no,wait_version,recipient_id,text)
    ON question TO aet_runner;

-- P1-22 runner can verify sources, record drift and seal a single dispatch result.
GRANT SELECT ON skill_archive TO aet_runner;
GRANT SELECT ON capability_package, capability_release, capability_tool_source, capability_expert_pin TO aet_runner;
GRANT UPDATE (drifted) ON capability_release TO aet_runner;
GRANT SELECT, INSERT, UPDATE (result) ON capability_dispatch TO aet_runner;
GRANT INSERT ON tool_result TO aet_runner;

GRANT SELECT ON capability_expert_control TO aet_runner;
GRANT EXECUTE ON FUNCTION bound_personal_model(uuid) TO aet_runner;
GRANT SELECT ON frozen_agent TO aet_runner;
GRANT SELECT ON agent_trial TO aet_runner;
GRANT SELECT (scope_id,trial_id,root_id,plan_id) ON agent_trial_receipt TO aet_runner;
GRANT SELECT (scope_id,plan_id,expires_at) ON agent_trial_plan TO aet_runner;
GRANT SELECT,INSERT (scope_id,trial_id,name,body),UPDATE (body,version) ON agent_trial_memory TO aet_runner;
GRANT SELECT,INSERT (scope_id,task_id,call_id,trial_id,receipt) ON agent_trial_effect TO aet_runner;
GRANT EXECUTE ON FUNCTION bound_preset_model(uuid) TO aet_runner;
GRANT SELECT ON received_preset TO aet_runner;
GRANT EXECUTE ON FUNCTION received_status() TO aet_runner;
GRANT EXECUTE ON FUNCTION bound_image_target(bigint,bigint,integer) TO aet_runner;
GRANT SELECT ON input_draft,input_file TO aet_runner;
GRANT SELECT,UPDATE (version,updated_at) ON work_file TO aet_runner;
GRANT SELECT,INSERT ON work_version,work_access TO aet_runner;
GRANT SELECT ON work_authors TO aet_runner;
GRANT SELECT ON revision_input_source,instance_retry,instance_input TO aet_runner;
GRANT UPDATE (state,applied_request_id) ON instance_input TO aet_runner;
GRANT EXECUTE ON FUNCTION inbox_task_available(bigint,bigint) TO aet_runner;
GRANT EXECUTE ON FUNCTION guide_results_available(bigint,bigint,integer) TO aet_runner;
GRANT SELECT,INSERT ON guide_finalization TO aet_runner;
GRANT EXECUTE ON FUNCTION read_space_skill(bigint,integer,text) TO aet_runner;

GRANT SELECT ON memory_records TO aet_runner;
GRANT SELECT ON goal_material,goal_origin TO aet_runner;
GRANT EXECUTE ON FUNCTION goal_valid(bigint,bigint) TO aet_runner;
GRANT EXECUTE ON FUNCTION goal_task_valid(bigint,bigint) TO aet_runner;
GRANT SELECT ON task_tool_policy TO aet_runner;
GRANT SELECT,INSERT ON delegated_tools TO aet_runner;
GRANT SELECT ON team_budget,task_edge TO aet_runner;
GRANT SELECT,INSERT ON team_decision_budget TO aet_runner;
GRANT EXECUTE ON FUNCTION team_pause_dependency(bigint,bigint) TO aet_runner;

-- Trusted batch admission only. A guest process never receives this role.
GRANT SELECT, INSERT ON delegation_batch,delegation_step,task_barrier,delegation_wait TO aet_runner;
GRANT EXECUTE ON FUNCTION barrier_status(bigint,bigint,integer,text) TO aet_runner;
GRANT INSERT(scope_id,root_id,revision_no,stop_epoch,resource_id,version) ON task TO aet_runner;
GRANT INSERT(scope_id,task_id,attempt_no) ON attempt TO aet_runner;
GRANT INSERT ON task_edge TO aet_runner;
GRANT SELECT, INSERT ON task_instance TO aet_runner;
GRANT SELECT, INSERT(scope_id,conversation_id,resource_id,version) ON chat_instance TO aet_runner;
GRANT INSERT(scope_id,task_id,attempt_no,event_id,action,action_version) ON outbox TO aet_runner;
GRANT SELECT ON supervisor_plan,supervisor_candidates,supervisor_receipt,supervisor_summary TO aet_runner;
GRANT SELECT,INSERT ON supervisor_decision TO aet_runner;
GRANT EXECUTE ON FUNCTION read_summary(bigint,bigint) TO aet_runner;
GRANT EXECUTE ON FUNCTION pinned_candidates(bigint,bigint) TO aet_runner;
GRANT SELECT,INSERT ON selected_input TO aet_runner;
GRANT SELECT ON replan_branches,replan_links TO aet_runner;

GRANT SELECT,INSERT ON team_delivery TO aet_runner;
GRANT SELECT ON work_deliveries,pending_writes TO aet_runner;
GRANT SELECT(scope_id,conversation_id,trial_id,entry_mode) ON conversation TO aet_runner;
GRANT SELECT ON result_files TO aet_runner;
GRANT EXECUTE ON FUNCTION current_team_sources(bigint,bigint) TO aet_runner;
GRANT EXECUTE ON FUNCTION published_source_available(bigint,bigint,integer) TO aet_runner;

GRANT EXECUTE ON FUNCTION mcp_access(bigint,bigint,bigint,boolean) TO aet_runner;
GRANT SELECT ON mcp_credential TO aet_runner;
GRANT SELECT ON mcp_publication TO aet_runner;
GRANT EXECUTE ON FUNCTION lock_mcp_publication(bigint,integer) TO aet_runner;
GRANT SELECT ON mcp_expert,execution_binding TO aet_runner;
GRANT SELECT,INSERT,UPDATE(response_hash) ON mcp_invocation TO aet_runner;
GRANT SELECT ON mcp_trace TO aet_runner;
GRANT EXECUTE ON FUNCTION issue_mcp_intent(bigint,bigint,bytea,jsonb) TO aet_runner;
GRANT SELECT ON mcp_package_pin,agent_mcp_operations TO aet_runner;
GRANT EXECUTE ON FUNCTION mcp_package_variable(bigint,text,text) TO aet_runner;
GRANT SELECT,INSERT,UPDATE(remote_task,remote_context,remote_question,question_id) ON a2a_exchange TO aet_runner;
GRANT INSERT ON a2a_artifact TO aet_runner;

GRANT SELECT,INSERT,UPDATE ON external_job TO aet_runner;
GRANT SELECT,UPDATE ON job_rotation TO aet_runner;
GRANT SELECT,INSERT,UPDATE ON job_connector,job_result_cache TO aet_runner;
GRANT SELECT ON job_read_grant,job_poll_candidates TO aet_runner;
GRANT EXECUTE ON FUNCTION issue_job_intent(bigint,bigint,jsonb,uuid,bytea),job_observation(uuid,text) TO aet_runner;
GRANT EXECUTE ON FUNCTION job_result_allowed(uuid) TO aet_runner;
GRANT SELECT,INSERT ON execution_wait,execution_wait_item,execution_child TO aet_runner;
GRANT UPDATE(resumed_epoch) ON execution_wait TO aet_runner;
GRANT UPDATE(job_id,delivered_step,delivered_wait_version) ON execution_child TO aet_runner;
GRANT SELECT ON job_prefetch_candidates TO aet_runner;
GRANT EXECUTE ON FUNCTION record_late_job(uuid,text,text,jsonb,bytea),job_repair_ready(uuid) TO aet_runner;
GRANT SELECT,INSERT ON mcp_job_receipt TO aet_runner;

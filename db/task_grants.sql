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
GRANT SELECT(scope_id,resource_id,version,mode,model_service,provider,model) ON model_disclosure TO aet_tasks;
GRANT EXECUTE ON FUNCTION matching_executor(bigint,integer) TO aet_tasks;
GRANT SELECT ON turn_stats TO aet_tasks;
GRANT UPDATE (title) ON conversation TO aet_tasks;
GRANT EXECUTE ON FUNCTION erase_conversation(bigint,bigint) TO aet_tasks;

GRANT SELECT ON context_capacity, context_calls TO aet_tasks;
GRANT SELECT ON visible_exchange TO aet_tasks;

-- 0015
GRANT SELECT ON tool_activity TO aet_tasks;

GRANT SELECT ON pending_writes,question TO aet_tasks;
GRANT UPDATE(answer,closed_at) ON question TO aet_tasks;
GRANT SELECT ON result_scope,result_activity TO aet_tasks;
GRANT EXECUTE ON FUNCTION received_status() TO aet_tasks;

GRANT SELECT,INSERT (scope_id,agent_id,draft_revision,mode,permissions),UPDATE (hidden_at) ON agent_trial TO aet_tasks;
GRANT SELECT,INSERT (scope_id,trial_id,agent_id,draft_revision,mode,input_hash,approval_hash),UPDATE (scope_id)
    ON agent_trial_plan TO aet_tasks;
GRANT SELECT,INSERT (scope_id,key_hash,request_hash,plan_id,trial_id,root_id) ON agent_trial_receipt TO aet_tasks;
GRANT SELECT ON agent_trial_index TO aet_tasks;
GRANT EXECUTE ON FUNCTION freeze_trial_binding(bigint,bigint,bigint,jsonb,bytea,jsonb),
    lock_trial_draft(bigint,bigint),trial_task_visible(bigint,bigint) TO aet_tasks;

GRANT EXECUTE ON FUNCTION instance_target_kind(bigint,bigint,integer) TO aet_tasks;
GRANT SELECT,INSERT (scope_id,conversation_id,resource_id,version) ON chat_instance TO aet_tasks;
GRANT SELECT,INSERT ON revision_input_source,instance_retry TO aet_tasks;
GRANT SELECT,INSERT (scope_id,root_id,task_id,revision_no,attempt_no,stop_epoch,kind,message,key_hash,input_hash)
    ON instance_input TO aet_tasks;
GRANT UPDATE (revision_no) ON root_task TO aet_tasks;
GRANT UPDATE (attempt_no,ready_at) ON task TO aet_tasks;
GRANT EXECUTE ON FUNCTION retryable_initial(bigint,bigint,integer),carry_revision_budget(bigint,bigint,bigint) TO aet_tasks;
GRANT EXECUTE ON FUNCTION bound_image_target(bigint,bigint,integer) TO aet_tasks;

GRANT SELECT,INSERT(scope_id,resource_id,version),UPDATE(root_id,revision_no),DELETE ON input_draft TO aet_tasks;
GRANT SELECT,INSERT(scope_id,draft_id,name,mime,object_key,digest,size_bytes),UPDATE(ordinal),DELETE ON input_file TO aet_tasks;
GRANT SELECT,DELETE ON input_disposal TO aet_tasks;
GRANT SELECT,INSERT,UPDATE (version,updated_at,deleted_at) ON work_file TO aet_tasks;
GRANT SELECT,INSERT,UPDATE (merged_into) ON work_version TO aet_tasks;
GRANT SELECT ON work_authors,work_recipients TO aet_tasks;
GRANT EXECUTE ON FUNCTION prepare_space_trial(bigint,integer) TO aet_tasks;
GRANT EXECUTE ON FUNCTION in_space(bigint,bigint,boolean) TO aet_tasks;

GRANT SELECT ON memory_access,memory_records TO aet_tasks;
GRANT SELECT(scope_id,resource_id,name,version), INSERT(scope_id,resource_id,name,body,source_root,source_event,source_version),
    UPDATE(body,version) ON native_memory TO aet_tasks;
GRANT SELECT,INSERT ON memory_receipt TO aet_tasks;
GRANT EXECUTE ON FUNCTION inbox_task_available(bigint,bigint),inbox_enqueue(bigint,bigint) TO aet_tasks;
GRANT SELECT,INSERT,UPDATE,DELETE ON task_message_subscription TO aet_tasks;
GRANT SELECT,INSERT ON task_message,task_message_delivery TO aet_tasks;
GRANT UPDATE(read_at) ON task_message_delivery TO aet_tasks;

GRANT SELECT ON task_edge,task_role_candidate,task_instance TO aet_tasks;
GRANT SELECT, INSERT ON team_budget,team_decision_budget TO aet_tasks;
GRANT SELECT ON team_budget_stop TO aet_tasks;
GRANT EXECUTE ON FUNCTION team_clock_read(bigint,bigint),team_clock_status(bigint,bigint) TO aet_tasks;
GRANT EXECUTE ON FUNCTION team_pause_dependency(bigint,bigint) TO aet_tasks;
GRANT SELECT,INSERT ON graph_stop TO aet_tasks;
GRANT SELECT ON personal_usage,shared_usage TO aet_tasks;
GRANT EXECUTE ON FUNCTION usage_ms(tstzmultirange) TO aet_tasks;
GRANT SELECT,INSERT ON goal_origin,goal_input TO aet_tasks;
GRANT SELECT ON work_deliveries,goal_material TO aet_tasks;
GRANT EXECUTE ON FUNCTION goal_valid(bigint,bigint) TO aet_tasks;
GRANT EXECUTE ON FUNCTION goal_task_valid(bigint,bigint) TO aet_tasks;
GRANT SELECT,INSERT ON read_only_goal TO aet_tasks;
GRANT INSERT (read_only) ON agent_trial_plan TO aet_tasks;
GRANT SELECT ON replan_branches,replan_links TO aet_tasks;
GRANT SELECT ON operation_status TO aet_tasks;
GRANT EXECUTE ON FUNCTION stop_operation_tracking(bigint,bigint,bigint) TO aet_tasks;

GRANT SELECT ON team_delivery TO aet_tasks;
GRANT EXECUTE ON FUNCTION published_source_available(bigint,bigint,integer) TO aet_tasks;
GRANT SELECT ON result_files TO aet_tasks;
GRANT EXECUTE ON FUNCTION current_team_sources(bigint,bigint) TO aet_tasks;
GRANT EXECUTE ON FUNCTION bind_mcp_expert(bigint,bigint,integer,bigint) TO aet_tasks;
GRANT SELECT ON mcp_trace,mcp_expert TO aet_tasks;
GRANT EXECUTE ON FUNCTION observe_mcp_operation(bigint,bigint,bigint,integer,text,uuid) TO aet_tasks;
GRANT EXECUTE ON FUNCTION mark_mcp_stop(bigint,bigint,bigint,integer),
    mcp_action_allowed(bigint,bigint,bigint,integer,text) TO aet_tasks;
GRANT SELECT ON a2a_exchange,a2a_artifact TO aet_tasks;

GRANT SELECT,UPDATE(state,callback_seq,hint_seq,hint_remote_id,next_poll_at,observed_at,completed_at,
    observation,error,result_expires_at,prefetch_after,cancel_state,cancel_receipt,read_at) ON external_job TO aet_tasks;
GRANT SELECT,INSERT,UPDATE ON job_read_grant,job_result_cache TO aet_tasks;
GRANT SELECT ON mcp_credential,mcp_publication TO aet_tasks;
GRANT EXECUTE ON FUNCTION job_callback_target(bigint,bigint,integer),job_observation(uuid,text),
    mcp_access(bigint,bigint,bigint,boolean),lock_mcp_publication(bigint,integer) TO aet_tasks;
GRANT EXECUTE ON FUNCTION job_result_allowed(uuid),job_grant_target(uuid) TO aet_tasks;
GRANT SELECT,INSERT,UPDATE ON job_connector TO aet_tasks;
GRANT SELECT ON execution_wait TO aet_tasks;
GRANT EXECUTE ON FUNCTION wake_execution_wait(bigint,bigint,integer,integer) TO aet_tasks;
GRANT EXECUTE ON FUNCTION job_cancel_allowed(uuid),mark_job_cancel(uuid),stop_job_tracking(uuid),
    record_late_job(uuid,text,text,jsonb,bytea),mcp_job_adoption_allowed(uuid),
    job_repair_ready(uuid),repair_job_operation(uuid,text,uuid) TO aet_tasks;
GRANT UPDATE(cancel_at) ON external_job TO aet_tasks;
GRANT SELECT ON mcp_job_receipt TO aet_tasks;
GRANT INSERT ON external_job TO aet_tasks;
GRANT EXECUTE ON FUNCTION repair_job_acceptance(uuid,bytea,jsonb,integer,integer),
    repair_job_unconfirmed(uuid,bytea,jsonb,text) TO aet_tasks;

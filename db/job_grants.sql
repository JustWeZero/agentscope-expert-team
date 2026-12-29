GRANT USAGE ON SCHEMA public TO aet_jobs;
GRANT SELECT,UPDATE(scope_id) ON membership TO aet_jobs;
GRANT SELECT(scope_id,root_id,revision_no) ON root_task TO aet_jobs;
GRANT SELECT ON job_poll_candidates,job_prefetch_candidates,job_read_grant,mcp_publication,mcp_credential TO aet_jobs;
GRANT SELECT,INSERT,UPDATE ON job_connector,job_result_cache TO aet_jobs;
GRANT SELECT,UPDATE ON job_rotation TO aet_jobs;
GRANT SELECT,UPDATE(state,observed_at,completed_at,error,observation,poll_count,failures,next_poll_at,
    poll_token,poll_until,result_expires_at,prefetch_after) ON external_job TO aet_jobs;
GRANT EXECUTE ON FUNCTION trial_task_visible(bigint,bigint),job_result_allowed(uuid),job_observation(uuid,text),
    mcp_access(bigint,bigint,bigint,boolean),lock_mcp_publication(bigint,integer),
    in_space(bigint,bigint,boolean) TO aet_jobs;
GRANT SELECT(scope_id,conversation_id,trial_id) ON conversation TO aet_jobs;
GRANT EXECUTE ON FUNCTION record_late_job(uuid,text,text,jsonb,bytea) TO aet_jobs;

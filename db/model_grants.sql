GRANT SELECT, UPDATE(scope_id) ON model_binding TO aet_scheduler;
GRANT SELECT, INSERT(scope_id,task_id,attempt_no,lease_epoch,step_no,binding_ref,mode),
    UPDATE(finished_at,outcome,provider_request_id,generation_id,input_tokens,output_tokens,first_ms,provider_ms)
    ON model_call TO aet_scheduler;

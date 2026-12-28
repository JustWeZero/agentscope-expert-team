-- A final answer must refer to a checked model checkpoint or to one sealed MCP result.
CREATE TABLE mcp_invocation (
    scope_id bigint, task_id bigint, attempt_no integer NOT NULL,
    request_id uuid NOT NULL, lease_epoch bigint NOT NULL,
    request_hash digest256 NOT NULL, response_hash digest256,
    PRIMARY KEY (scope_id,task_id),
    UNIQUE (scope_id,task_id,request_id),
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);
ALTER TABLE mcp_invocation ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON mcp_invocation USING (
    EXISTS (SELECT FROM task t WHERE (t.scope_id,t.task_id)=(mcp_invocation.scope_id,mcp_invocation.task_id))
);
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_invocation FOR EACH ROW EXECUTE FUNCTION fixed_fields('response_hash');
CREATE FUNCTION seal_mcp_result() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.response_hash IS NOT NULL THEN
        RAISE EXCEPTION 'MCP result is immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER seal BEFORE UPDATE ON mcp_invocation FOR EACH ROW EXECUTE FUNCTION seal_mcp_result();

ALTER TABLE expert_output
    DROP CONSTRAINT expert_output_scope_id_task_id_final_request_id_fkey,
    ADD COLUMN mcp_request_id uuid,
    ADD COLUMN model_request_id uuid GENERATED ALWAYS AS (
        CASE WHEN mcp_request_id IS NULL THEN final_request_id END
    ) STORED,
    ADD CHECK (mcp_request_id IS NULL OR mcp_request_id IS NOT DISTINCT FROM final_request_id),
    ADD FOREIGN KEY (scope_id,task_id,mcp_request_id)
        REFERENCES mcp_invocation(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED,
    ADD FOREIGN KEY (scope_id,task_id,model_request_id)
        REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED;
DROP TRIGGER guard_result ON expert_output;
CREATE TRIGGER guard_result BEFORE INSERT ON expert_output FOR EACH ROW
    WHEN (NEW.mcp_request_id IS NULL) EXECUTE FUNCTION guard_result();
CREATE FUNCTION guard_mcp_result() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM public.event e JOIN public.task t USING(scope_id,task_id,attempt_no,lease_epoch)
        JOIN public.mcp_invocation i USING(scope_id,task_id,attempt_no,lease_epoch)
        JOIN public.mcp_expert x USING(scope_id,resource_id,version)
        WHERE (e.scope_id,e.task_id,e.attempt_no,e.event_id)=(NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.event_id)
          AND e.kind='task.done' AND t.state='running' AND t.due>clock_timestamp()
          AND i.request_id=NEW.mcp_request_id AND i.response_hash=sha256(convert_to(NEW.body,'UTF8'))
    ) THEN RAISE EXCEPTION 'invalid MCP receipt' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_mcp_result() FROM PUBLIC;
CREATE TRIGGER guard_external BEFORE INSERT ON expert_output FOR EACH ROW
    WHEN (NEW.mcp_request_id IS NOT NULL) EXECUTE FUNCTION guard_mcp_result();

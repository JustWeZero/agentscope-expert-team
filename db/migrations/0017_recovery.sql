-- Before takeover support every transition had to use the requesting lease.
ALTER TABLE tool_call ADD COLUMN writer_epoch bigint CHECK (writer_epoch > 0);
DROP TRIGGER fixed ON tool_call;
DROP TRIGGER guard ON tool_call;
UPDATE tool_call t SET writer_epoch=c.lease_epoch
    FROM checkpoint c JOIN model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,
                                                lease_epoch,request_id,response_hash)
    WHERE (t.scope_id,t.task_id,t.attempt_no,t.call_path,t.step_no,t.reply_id,t.request_id)=
          (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.step_no,c.reply_id,c.request_id)
      AND m.outcome='completed';
ALTER TABLE tool_call ALTER COLUMN writer_epoch SET NOT NULL;
CREATE TRIGGER fixed BEFORE UPDATE ON tool_call FOR EACH ROW EXECUTE FUNCTION
    fixed_fields('started_at','finished_at','result_hash','consumed_by','wait_version','writer_epoch');

CREATE OR REPLACE FUNCTION guard_tool() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    job task;
BEGIN
    job := lock_execution(NEW.scope_id,NEW.task_id);
    IF (job.attempt_no,job.lease_epoch) IS DISTINCT FROM (NEW.attempt_no,NEW.writer_epoch)
        OR NOT EXISTS (
        SELECT FROM checkpoint c JOIN model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,
                                                          lease_epoch,request_id,response_hash)
        WHERE (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.step_no,c.reply_id,c.request_id)=
              (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.call_path,NEW.step_no,NEW.reply_id,NEW.request_id)
          AND m.revision_no=job.revision_no AND m.outcome='completed'
          AND (c.lease_epoch=job.lease_epoch OR (TG_OP='UPDATE' AND c.lease_epoch<job.lease_epoch))
    ) THEN
        RAISE EXCEPTION 'unverified tool request' USING ERRCODE='23514';
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.started_at IS NOT NULL THEN
            RAISE EXCEPTION 'missing pending tool' USING ERRCODE='23514';
        END IF;
    ELSIF OLD.wait_version IS NOT NULL OR OLD.consumed_by IS NOT NULL OR
          (OLD.started_at IS NULL AND (NEW.started_at IS NULL OR NEW.finished_at IS NOT NULL OR NEW.wait_version IS NOT NULL)) OR
          (OLD.started_at IS NOT NULL AND OLD.started_at IS DISTINCT FROM NEW.started_at) OR
          (OLD.finished_at IS NULL AND NEW.consumed_by IS NOT NULL) OR
          (OLD.finished_at IS NOT NULL AND (OLD.finished_at,OLD.result_hash) IS DISTINCT FROM (NEW.finished_at,NEW.result_hash)) THEN
        RAISE EXCEPTION 'invalid tool transition' USING ERRCODE='23514';
    END IF;
    IF NEW.consumed_by IS NOT NULL AND NOT EXISTS (
        SELECT FROM current_checkpoint c JOIN model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,
                                                                  lease_epoch,request_id,response_hash)
        WHERE (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.request_id,c.lease_epoch,c.reply_id)=
              (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.call_path,NEW.consumed_by,job.lease_epoch,NEW.reply_id)
          AND c.step_no>NEW.step_no+1 AND m.purpose='continuation'
    ) THEN
        RAISE EXCEPTION 'invalid consumer' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard BEFORE INSERT OR UPDATE ON tool_call FOR EACH ROW EXECUTE FUNCTION guard_tool();

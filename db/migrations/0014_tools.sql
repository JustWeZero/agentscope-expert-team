-- Validate any 0013 backfill before altering tables in this same migration transaction.
SET CONSTRAINTS ALL IMMEDIATE;

-- A release may pin several read-only sources. Only deployment can publish or revoke.
CREATE TABLE read_source (
    scope_id bigint,
    resource_id bigint,
    version integer,
    definition jsonb NOT NULL CHECK (jsonb_typeof(definition)='object'),
    PRIMARY KEY (scope_id,resource_id,version),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES resource_version
);
CREATE TABLE read_record (
    scope_id bigint,
    resource_id bigint,
    version integer,
    object_id nonempty,
    fields jsonb NOT NULL CHECK (jsonb_typeof(fields)='object'),
    PRIMARY KEY (scope_id,resource_id,version,object_id),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES read_source
);
CREATE TABLE preset_tool (
    scope_id bigint,
    resource_id bigint,
    version integer,
    tool_id bigint,
    tool_version integer NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (scope_id,resource_id,version,tool_id),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES model_binding,
    FOREIGN KEY (scope_id,tool_id,tool_version) REFERENCES read_source
);
CREATE TRIGGER fixed BEFORE UPDATE ON read_record FOR EACH ROW EXECUTE FUNCTION fixed_fields();
CREATE TRIGGER fixed BEFORE UPDATE ON read_source FOR EACH ROW EXECUTE FUNCTION fixed_fields();
CREATE TRIGGER fixed BEFORE UPDATE ON preset_tool FOR EACH ROW EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER revoke BEFORE UPDATE ON preset_tool FOR EACH ROW EXECUTE FUNCTION revoke_once();

-- One clock per task, independent of driver/lease. A stopped clock cannot be replenished.
CREATE TABLE execution_budget (
    scope_id bigint,
    task_id bigint,
    max_steps integer NOT NULL CHECK (max_steps > 0),
    active_ms integer NOT NULL CHECK (active_ms > 0),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    stopped_at timestamptz,
    used integer NOT NULL DEFAULT 1 CHECK (used BETWEEN 1 AND max_steps),
    PRIMARY KEY (scope_id,task_id),
    FOREIGN KEY (scope_id,task_id) REFERENCES task ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON execution_budget FOR EACH ROW EXECUTE FUNCTION fixed_fields('used','stopped_at');
CREATE FUNCTION halt_clock() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE public.execution_budget SET stopped_at=clock_timestamp()
        WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id AND stopped_at IS NULL;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION halt_clock() FROM PUBLIC;
CREATE TRIGGER halt AFTER UPDATE OF state ON task FOR EACH ROW
    WHEN (NEW.state IN ('waiting','done','failed','cancelled')) EXECUTE FUNCTION halt_clock();

-- No raw argument or tool body in the SQL ledger. Step data live in pinned objects.
CREATE TABLE tool_call (
    scope_id bigint,
    task_id bigint,
    attempt_no integer NOT NULL,
    call_path nonempty NOT NULL,
    step_no integer NOT NULL,
    request_id uuid NOT NULL,
    reply_id nonempty NOT NULL,
    call_id nonempty NOT NULL,
    ordinal integer NOT NULL DEFAULT 0 CHECK (ordinal >= 0),
    source_id bigint NOT NULL,
    source_version integer NOT NULL,
    input_hash digest256 NOT NULL,
    started_at timestamptz,
    finished_at timestamptz,
    result_hash digest256,
    consumed_by uuid,
    wait_version integer,
    PRIMARY KEY (scope_id,task_id,call_id),
    UNIQUE (scope_id,task_id,request_id,ordinal),
    FOREIGN KEY (scope_id,task_id,attempt_no,call_path,step_no) REFERENCES checkpoint ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,request_id) REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (scope_id,task_id,consumed_by) REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (scope_id,source_id,source_version) REFERENCES read_source,
    CHECK ((finished_at IS NULL)=(result_hash IS NULL)),
    CHECK (finished_at IS NULL OR started_at IS NOT NULL),
    CHECK (consumed_by IS NULL OR result_hash IS NOT NULL),
    CHECK (wait_version IS NULL OR (wait_version>0 AND started_at IS NOT NULL AND finished_at IS NULL))
);
CREATE TRIGGER fixed BEFORE UPDATE ON tool_call FOR EACH ROW EXECUTE FUNCTION
    fixed_fields('started_at','finished_at','result_hash','consumed_by','wait_version');
CREATE FUNCTION guard_tool() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    job task;
BEGIN
    job := lock_execution(NEW.scope_id,NEW.task_id);
    IF job.attempt_no IS DISTINCT FROM NEW.attempt_no OR NOT EXISTS (
        SELECT FROM checkpoint c JOIN model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,request_id,response_hash)
        WHERE (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.step_no,c.reply_id,c.request_id,c.lease_epoch)=
              (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.call_path,NEW.step_no,NEW.reply_id,NEW.request_id,job.lease_epoch)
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
        SELECT FROM current_checkpoint c JOIN model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,request_id,response_hash)
        WHERE (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.request_id,c.lease_epoch)=
              (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.call_path,NEW.consumed_by,job.lease_epoch)
          AND c.step_no>NEW.step_no+1 AND m.purpose='continuation'
    ) THEN
        RAISE EXCEPTION 'invalid consumer' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard BEFORE INSERT OR UPDATE ON tool_call FOR EACH ROW EXECUTE FUNCTION guard_tool();

DO $$
DECLARE tbl text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['read_source','read_record','preset_tool','execution_budget','tool_call'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',tbl);
        EXECUTE format('CREATE POLICY own_scope ON %I USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled))',tbl);
    END LOOP;
END $$;

ALTER TABLE event ADD COLUMN step_no integer CHECK(step_no>0),
    ADD COLUMN remaining_steps integer CHECK(remaining_steps>=0),
    ADD COLUMN remaining_ms integer CHECK(remaining_ms>=0),
    ADD COLUMN call_id nonempty,
    ADD COLUMN ordinal integer CHECK(ordinal>=0),
    ADD FOREIGN KEY (scope_id,task_id,call_id) REFERENCES tool_call DEFERRABLE INITIALLY DEFERRED;
DROP INDEX lease_events;
CREATE UNIQUE INDEX lease_events ON event(scope_id,task_id,attempt_no,kind,lease_epoch)
    WHERE lease_epoch IS NOT NULL AND kind NOT IN
    ('step.completed','expert.delta','expert.reasoning','context.compacting','context.compacted',
     'expert.intermediate','tool.started','tool.finished');
CREATE UNIQUE INDEX tool_events ON event(scope_id,task_id,call_id,kind) WHERE call_id IS NOT NULL;
ALTER TABLE expert_output DROP CONSTRAINT expert_output_failure_check;
ALTER TABLE expert_output ADD CHECK (failure IN ('model_unavailable','model_unknown','model_incomplete','storage_unavailable',
    'sandbox_unavailable','invalid_candidate','tool_denied','authorization_changed','context_full','summary_failed',
    'budget_exhausted','tool_unknown'));

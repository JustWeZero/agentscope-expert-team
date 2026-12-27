CREATE TABLE native_binding (
    scope_id bigint,
    resource_id bigint,
    version integer,
    name nonempty,
    tool_id bigint NOT NULL,
    tool_version integer NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (scope_id,resource_id,version,name),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES model_binding,
    FOREIGN KEY (scope_id,tool_id,tool_version) REFERENCES resource_version
);
CREATE INDEX native_source ON native_binding(scope_id,tool_id,tool_version);
CREATE TRIGGER fixed BEFORE UPDATE ON native_binding FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER revoke BEFORE UPDATE ON native_binding FOR EACH ROW EXECUTE FUNCTION revoke_once();

CREATE TABLE native_memory (
    scope_id bigint,
    resource_id bigint,
    name nonempty,
    body nonempty NOT NULL CHECK (length(body)<=4096),
    version integer NOT NULL DEFAULT 1 CHECK (version>0),
    PRIMARY KEY (scope_id,resource_id,name),
    FOREIGN KEY (scope_id,resource_id) REFERENCES resource
);
CREATE TABLE native_question (
    scope_id bigint,
    root_id bigint NOT NULL,
    revision_no integer NOT NULL,
    task_id bigint,
    attempt_no integer NOT NULL,
    question_id bigint NOT NULL,
    call_id text,
    PRIMARY KEY(scope_id,task_id,call_id),
    FOREIGN KEY(scope_id,task_id,call_id) REFERENCES tool_call ON DELETE CASCADE,
    FOREIGN KEY(scope_id,root_id,revision_no,task_id,attempt_no,question_id)
        REFERENCES question ON DELETE CASCADE
);

ALTER TABLE native_memory ENABLE ROW LEVEL SECURITY;
ALTER TABLE native_binding ENABLE ROW LEVEL SECURITY;
ALTER TABLE native_question ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON native_memory USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE POLICY own ON native_binding USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE POLICY own ON native_question USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

-- Move the start instant by exactly the user's wait. Leave used steps and active limit unchanged.
DROP TRIGGER fixed ON execution_budget;
CREATE TRIGGER fixed BEFORE UPDATE ON execution_budget FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('used','stopped_at','started_at');
CREATE FUNCTION continue_active_clock() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    UPDATE public.execution_budget
       SET started_at=started_at+(clock_timestamp()-stopped_at),stopped_at=NULL
     WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id AND stopped_at IS NOT NULL;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION continue_active_clock() FROM PUBLIC;
CREATE TRIGGER resume_clock AFTER UPDATE OF state ON task FOR EACH ROW
    WHEN (OLD.state='waiting' AND NEW.state='ready') EXECUTE FUNCTION continue_active_clock();

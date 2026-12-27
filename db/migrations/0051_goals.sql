-- Only the initial recipient sees the original prompt. Later tool access is
-- recorded by exact attempt, so a retry cannot inherit a prior delivery.
CREATE VIEW work_deliveries WITH (security_barrier=true) AS
    SELECT f.scope_id,f.root_id,f.file_id,1 AS version,t.task_id,m.attempt_no,'model' AS recipient
    FROM work_file f JOIN task t USING(scope_id,root_id)
    JOIN model_call m USING(scope_id,task_id)
    WHERE f.input_id IS NOT NULL AND f.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
          (a.scope_id,a.root_id,a.revision_no)=(t.scope_id,t.root_id,t.revision_no))
      AND f.revision_no=coalesce((SELECT x.source_revision FROM revision_input_source x
          WHERE (x.scope_id,x.root_id,x.revision_no)=(t.scope_id,t.root_id,t.revision_no)),t.revision_no)
      AND m.mode='live' AND m.purpose<>'summary'
      AND (m.provider_request_id IS NOT NULL OR m.outcome='completed')
    UNION
    SELECT w.scope_id,w.root_id,w.file_id,w.version,w.task_id,c.attempt_no,
           CASE WHEN m.provider_request_id IS NOT NULL OR m.outcome='completed' THEN 'model' ELSE 'agent' END
    FROM work_access w JOIN tool_call c USING(scope_id,task_id,call_id)
    LEFT JOIN model_call m ON (m.scope_id,m.task_id,m.request_id)=(c.scope_id,c.task_id,c.consumed_by)
        AND m.mode='live'
    WHERE w.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

CREATE OR REPLACE VIEW work_recipients WITH (security_barrier=true) AS
    SELECT DISTINCT scope_id,root_id,file_id,version,task_id,recipient FROM work_deliveries;

CREATE TABLE goal_origin (
    scope_id bigint,
    root_id bigint,
    source_root_id bigint NOT NULL CHECK (source_root_id<root_id),
    source_revision_no integer NOT NULL,
    PRIMARY KEY(scope_id,root_id),
    UNIQUE(scope_id,root_id,source_root_id,source_revision_no),
    FOREIGN KEY(scope_id,root_id) REFERENCES root_task ON DELETE CASCADE,
    FOREIGN KEY(scope_id,source_root_id,source_revision_no) REFERENCES revision DEFERRABLE INITIALLY DEFERRED
);

-- A reference protects only the exact producer attempt/event or immutable file.
-- New inputs are never added to work_access, which is scoped to a single tree.
CREATE TABLE goal_input (
    scope_id bigint,
    root_id bigint,
    input_no integer CHECK(input_no BETWEEN 1 AND 16),
    source_root_id bigint NOT NULL,
    source_revision_no integer NOT NULL,
    task_id bigint NOT NULL,
    attempt_no integer NOT NULL,
    artifact_id bigint NOT NULL,
    version integer NOT NULL CHECK(version>0),
    file_id bigint,
    file_version integer,
    CHECK((file_id IS NULL)=(file_version IS NULL)),
    PRIMARY KEY(scope_id,root_id,input_no),
    FOREIGN KEY(scope_id,root_id,source_root_id,source_revision_no)
        REFERENCES goal_origin(scope_id,root_id,source_root_id,source_revision_no) ON DELETE CASCADE,
    FOREIGN KEY(scope_id,source_root_id,source_revision_no,task_id)
        REFERENCES task(scope_id,root_id,revision_no,task_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY(scope_id,task_id,attempt_no,artifact_id) REFERENCES event DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY(scope_id,source_root_id,file_id,file_version) REFERENCES work_version DEFERRABLE INITIALLY DEFERRED
);
CREATE UNIQUE INDEX goal_artifact ON goal_input(scope_id,root_id,artifact_id) WHERE file_id IS NULL;
CREATE UNIQUE INDEX goal_version ON goal_input(scope_id,root_id,file_id,file_version) WHERE file_id IS NOT NULL;
CREATE INDEX goal_source ON goal_origin(scope_id,source_root_id);
ALTER TABLE goal_origin ENABLE ROW LEVEL SECURITY;
ALTER TABLE goal_input ENABLE ROW LEVEL SECURITY;
CREATE TRIGGER fixed BEFORE UPDATE ON goal_origin FOR EACH ROW EXECUTE FUNCTION fixed_fields();
CREATE TRIGGER fixed BEFORE UPDATE ON goal_input FOR EACH ROW EXECUTE FUNCTION fixed_fields();
CREATE POLICY own ON goal_origin USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND EXISTS (
        SELECT FROM root_task n JOIN conversation c USING(scope_id,conversation_id)
        JOIN root_task r USING(scope_id,conversation_id)
        WHERE (n.scope_id,n.root_id,r.root_id,r.revision_no)=
            (goal_origin.scope_id,goal_origin.root_id,goal_origin.source_root_id,goal_origin.source_revision_no)
          AND c.trial_id IS NULL AND c.entry_mode<>'once' AND r.state IN ('done','partial','failed','cancelled')
    )
);
CREATE POLICY own ON goal_input USING (EXISTS (
    SELECT FROM goal_origin g WHERE (g.scope_id,g.root_id)=(goal_input.scope_id,goal_input.root_id)
));

-- The worker can resolve only a selection made by its owner. The view rechecks
-- the same release, producer, tool and file grants as the results catalogue.
CREATE VIEW goal_material WITH (security_barrier=true) AS
    SELECT i.*,p.name AS producer,x.name AS tool,o.body,x.content,x.structured,
           f.name,f.mime,v.object_key,v.digest,v.size_bytes
    FROM goal_input i JOIN task t ON (t.scope_id,t.root_id,t.revision_no,t.task_id,t.attempt_no)=
         (i.scope_id,i.source_root_id,i.source_revision_no,i.task_id,i.attempt_no)
    JOIN root_task r ON (r.scope_id,r.root_id,r.revision_no)=(t.scope_id,t.root_id,t.revision_no)
    JOIN root_task n ON (n.scope_id,n.root_id,n.conversation_id)=(i.scope_id,i.root_id,r.conversation_id)
    JOIN conversation c ON (c.scope_id,c.conversation_id)=(n.scope_id,n.conversation_id)
    JOIN membership m ON m.scope_id=i.scope_id
    JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
    JOIN event e ON (e.scope_id,e.task_id,e.attempt_no,e.event_id)=(i.scope_id,i.task_id,i.attempt_no,i.artifact_id)
    LEFT JOIN expert_output o ON e.kind='task.done' AND i.version=1 AND
        (o.scope_id,o.task_id,o.attempt_no,o.event_id)=(e.scope_id,e.task_id,e.attempt_no,e.event_id)
    LEFT JOIN result_scope x ON e.kind='tool.finished' AND
        (x.scope_id,x.root_id,x.task_id,x.attempt_no,x.call_id,x.version)=
        (t.scope_id,t.root_id,e.task_id,e.attempt_no,e.call_id,i.version)
    LEFT JOIN work_file f ON (f.scope_id,f.root_id,f.file_id)=(i.scope_id,i.source_root_id,i.file_id)
    LEFT JOIN work_version v ON (v.scope_id,v.root_id,v.file_id,v.version)=
        (i.scope_id,i.source_root_id,i.file_id,i.file_version)
    WHERE i.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND c.trial_id IS NULL AND p.available AND t.state='done'
      AND r.state IN ('done','partial','failed','cancelled')
      AND (o.body IS NOT NULL OR (x.error IS NULL AND (x.content IS NOT NULL OR x.structured IS NOT NULL)))
      AND (i.file_id IS NULL OR (o.body IS NOT NULL AND NOT v.conflict AND EXISTS (
          SELECT FROM work_deliveries d WHERE d.recipient='model' AND
          (d.scope_id,d.root_id,d.file_id,d.version,d.task_id,d.attempt_no)=
          (i.scope_id,i.source_root_id,i.file_id,i.file_version,i.task_id,i.attempt_no)
      ) AND (v.writer_task IS NULL OR EXISTS (SELECT FROM work_authors a WHERE a.editable AND
          (a.scope_id,a.root_id,a.task_id)=(v.scope_id,v.root_id,v.writer_task)))));

CREATE FUNCTION goal_valid(sid bigint,rid bigint) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE parent bigint;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint THEN RETURN false; END IF;
    LOOP
        SELECT source_root_id INTO parent FROM public.goal_origin WHERE scope_id=sid AND root_id=rid;
        IF NOT FOUND THEN RETURN true; END IF;
        IF EXISTS (SELECT FROM public.goal_input i WHERE i.scope_id=sid AND i.root_id=rid AND
            NOT EXISTS (SELECT FROM public.goal_material v WHERE (v.scope_id,v.root_id,v.input_no)=(sid,rid,i.input_no)))
        THEN RETURN false; END IF;
        rid := parent;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION goal_valid(bigint,bigint) FROM PUBLIC;

-- No new write intent is created while a referenced goal has an unresolved
-- operation. Reconciliation keeps the original operation id and its own task.
CREATE FUNCTION guard_goal_intent() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE rid bigint;
BEGIN
    SELECT root_id INTO rid FROM public.task WHERE (scope_id,task_id)=(NEW.scope_id,NEW.task_id);
    LOOP
        SELECT source_root_id INTO rid FROM public.goal_origin WHERE scope_id=NEW.scope_id AND root_id=rid;
        IF NOT FOUND THEN RETURN NEW; END IF;
        IF EXISTS (SELECT FROM public.operation o JOIN public.task t USING(scope_id,task_id)
                   WHERE t.scope_id=NEW.scope_id AND t.root_id=rid AND o.observation IN ('sending','accepted','unknown'))
        THEN RAISE EXCEPTION 'verify previous operation' USING ERRCODE='23514'; END IF;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION guard_goal_intent() FROM PUBLIC;
CREATE TRIGGER source_pending BEFORE INSERT ON intent FOR EACH ROW EXECUTE FUNCTION guard_goal_intent();

-- Validate the origin again in the transaction reserving a remote call or
-- sealing an answer. This also covers continuation and recovery callers.
CREATE FUNCTION goal_task_valid(sid bigint,tid bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT NOT EXISTS (
        SELECT FROM public.task t JOIN public.goal_origin g USING(scope_id,root_id)
        WHERE (t.scope_id,t.task_id)=(sid,tid) AND NOT public.goal_valid(sid,t.root_id)
    )
$$;
REVOKE ALL ON FUNCTION goal_task_valid(bigint,bigint) FROM PUBLIC;
CREATE FUNCTION require_goal_inputs() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF NOT public.goal_task_valid(NEW.scope_id,NEW.task_id) THEN
        RAISE EXCEPTION 'goal inputs unavailable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION require_goal_inputs() FROM PUBLIC;
CREATE TRIGGER current_sources BEFORE INSERT ON model_call FOR EACH ROW EXECUTE FUNCTION require_goal_inputs();
CREATE TRIGGER current_sources BEFORE INSERT ON tool_call FOR EACH ROW EXECUTE FUNCTION require_goal_inputs();
CREATE TRIGGER current_sources BEFORE INSERT ON expert_output FOR EACH ROW
    WHEN (NEW.body IS NOT NULL) EXECUTE FUNCTION require_goal_inputs();
CREATE POLICY goal_source_access ON expert_output AS RESTRICTIVE FOR SELECT
    USING (body IS NULL OR goal_task_valid(scope_id,task_id));

CREATE TABLE supervisor_plan (
    scope_id bigint,
    task_id bigint,
    definition jsonb NOT NULL,
    autonomous boolean NOT NULL,
    PRIMARY KEY(scope_id,task_id),
    FOREIGN KEY(scope_id,task_id) REFERENCES task ON DELETE CASCADE
);

CREATE TABLE supervisor_decision (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    step_no integer,
    decision_no integer NOT NULL,
    request_id uuid NOT NULL UNIQUE REFERENCES model_call(request_id) ON DELETE CASCADE,
    through_id bigint NOT NULL,
    action text NOT NULL CHECK (action IN ('delegate','wait','revise','deliver','stop')),
    feedback text,
    PRIMARY KEY(scope_id,task_id,attempt_no,step_no),
    UNIQUE(scope_id,task_id,decision_no),
    FOREIGN KEY(scope_id,task_id) REFERENCES supervisor_plan ON DELETE CASCADE,
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);

CREATE TABLE supervisor_receipt (
    scope_id bigint,
    task_id bigint,
    receipt_no bigint GENERATED ALWAYS AS IDENTITY,
    child_id bigint NOT NULL,
    attempt_no integer NOT NULL,
    state text NOT NULL CHECK (state IN ('done','failed','cancelled')),
    PRIMARY KEY(scope_id,task_id,receipt_no),
    UNIQUE(scope_id,child_id,attempt_no),
    FOREIGN KEY(scope_id,task_id) REFERENCES supervisor_plan ON DELETE CASCADE,
    FOREIGN KEY(scope_id,child_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);

DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['supervisor_plan','supervisor_decision','supervisor_receipt'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',rel);
        EXECUTE format('CREATE POLICY own ON %I USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled))',rel);
        EXECUTE format('CREATE TRIGGER fixed BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION fixed_fields()',rel);
    END LOOP;
END $$;

CREATE FUNCTION freeze_supervisor() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    doc jsonb;
    limits jsonb;
    selected integer;
    automatic boolean;
BEGIN
    SELECT b.trial_definition INTO doc FROM public.agent_binding b
      JOIN public.agent_draft d USING(scope_id,agent_id)
      JOIN public.root_task r ON (r.scope_id,r.root_id)=(NEW.scope_id,NEW.root_id)
      JOIN public.conversation c ON (c.scope_id,c.conversation_id,c.trial_id)=(r.scope_id,r.conversation_id,b.trial_id)
      WHERE (b.scope_id,b.resource_id,b.version,d.kind)=(NEW.scope_id,NEW.resource_id,NEW.version,'supervisor')
        AND b.trial_id IS NOT NULL;
    IF doc IS NULL AND NOT EXISTS (
        SELECT FROM public.agent_publication p JOIN public.agent_draft a USING(scope_id,agent_id)
        WHERE (p.scope_id,p.resource_id,p.version,a.kind)=(NEW.scope_id,NEW.resource_id,NEW.version,'supervisor')
        UNION ALL
        SELECT FROM public.space_agent_reference x JOIN public.space_agent a USING(org_id,workspace_id,agent_id)
        WHERE (x.scope_id,x.resource_id,x.version,a.kind)=(NEW.scope_id,NEW.resource_id,NEW.version,'supervisor')
        UNION ALL
        SELECT FROM public.received_status() p
        WHERE (p.scope_id,p.resource_id,p.version,p.kind)=(NEW.scope_id,NEW.resource_id,NEW.version,'supervisor')
    ) THEN RETURN NULL; END IF;

    IF doc IS NULL THEN
        SELECT t.content || jsonb_build_object('name',t.name) INTO STRICT doc FROM public.chat_target t
          WHERE (t.scope_id,t.resource_id,t.version,t.kind)=(NEW.scope_id,NEW.resource_id,NEW.version,'supervisor');
    END IF;
    doc := jsonb_build_object('name',doc->'name','candidates',coalesce(doc->'candidates','[]'::jsonb),'team',doc->'team');
    automatic:=coalesce(doc#>>'{team,mode}'='autonomous',false);
    INSERT INTO public.supervisor_plan VALUES(NEW.scope_id,NEW.task_id,doc,automatic);
    IF NOT automatic THEN RETURN NULL; END IF;

    INSERT INTO public.task_role_candidate(scope_id,task_id,resource_id,version)
        SELECT NEW.scope_id,NEW.task_id,c.resource_id,c.version
          FROM jsonb_array_elements(doc->'candidates') wanted
          JOIN public.chat_target c ON c.origin=wanted->>'origin'
            AND coalesce(c.agent_id,c.resource_id)=(wanted->>'id')::bigint AND c.version=(wanted->>'version')::integer
          WHERE c.scope_id=NEW.scope_id AND c.kind IN ('native','external');
    GET DIAGNOSTICS selected = ROW_COUNT;
    IF selected<>jsonb_array_length(doc->'candidates') THEN
        RAISE EXCEPTION 'unavailable team candidate' USING ERRCODE='P0002';
    END IF;
    limits:=doc#>'{team,budget}';
    INSERT INTO public.team_budget(scope_id,root_id,parallel,depth,per_expert,retries,queue_seconds,attempt_seconds,active_seconds)
        VALUES(NEW.scope_id,NEW.root_id,(limits->>'parallel')::integer,(limits->>'depth')::integer,
            (limits->>'per_expert')::integer,(limits->>'retries')::integer,(limits->>'queue_seconds')::integer,
            (limits->>'attempt_seconds')::integer,(limits->>'active_seconds')::integer)
        ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION freeze_supervisor() FROM PUBLIC;
CREATE TRIGGER freeze_supervisor AFTER INSERT ON task FOR EACH ROW EXECUTE FUNCTION freeze_supervisor();

CREATE VIEW supervisor_candidates WITH (security_barrier=true) AS
    SELECT p.scope_id,p.task_id,p.resource_id,p.version,c.name,c.kind,c.origin,
           coalesce(c.agent_id,c.resource_id) AS agent_id,coalesce(c.content->'tools',c.builtins,'[]'::jsonb) AS tools
    FROM task_role_candidate p JOIN chat_target c USING(scope_id,resource_id,version)
    WHERE p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

CREATE FUNCTION deliver_supervisor_receipt() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE parent_id bigint;
BEGIN
    INSERT INTO public.supervisor_receipt(scope_id,task_id,child_id,attempt_no,state)
        SELECT e.scope_id,e.source_id,NEW.task_id,NEW.attempt_no,NEW.state
          FROM public.task_edge e JOIN public.supervisor_plan p
            ON (p.scope_id,p.task_id)=(e.scope_id,e.source_id)
          JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no)=(e.scope_id,e.root_id,e.revision_no)
          WHERE (e.scope_id,e.target_id,e.kind)=(NEW.scope_id,NEW.task_id,'delegate')
            AND p.autonomous AND r.state='active' AND r.stop_epoch=NEW.stop_epoch
        ON CONFLICT DO NOTHING RETURNING task_id INTO parent_id;
    IF parent_id IS NOT NULL THEN
        UPDATE public.task t SET state='ready',ready_at=clock_timestamp()
          WHERE (t.scope_id,t.task_id,t.state)=(NEW.scope_id,parent_id,'waiting')
            AND NOT EXISTS (SELECT FROM public.question q WHERE (q.scope_id,q.task_id,q.attempt_no)=
                (t.scope_id,t.task_id,t.attempt_no) AND q.closed_at IS NULL);
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION deliver_supervisor_receipt() FROM PUBLIC;
CREATE TRIGGER supervisor_receipt AFTER UPDATE OF state ON task FOR EACH ROW
    WHEN (NEW.state IN ('done','failed','cancelled') AND OLD.state<>NEW.state)
    EXECUTE FUNCTION deliver_supervisor_receipt();

CREATE FUNCTION resume_supervisor() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF EXISTS (SELECT FROM public.supervisor_plan WHERE (scope_id,task_id)=(NEW.scope_id,NEW.task_id)) THEN
        WITH prior AS (
            DELETE FROM public.outbox WHERE (scope_id,task_id,attempt_no)=(NEW.scope_id,NEW.task_id,NEW.attempt_no)
              AND action='dispatch' AND consumed_at IS NOT NULL
            RETURNING scope_id,task_id,attempt_no,action,action_version,event_id
        )
        INSERT INTO public.outbox(scope_id,task_id,attempt_no,action,action_version,event_id)
          SELECT * FROM prior;
        PERFORM pg_notify('aet_queue','');
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION resume_supervisor() FROM PUBLIC;
CREATE TRIGGER supervisor_resume AFTER UPDATE OF state ON task FOR EACH ROW
    WHEN (OLD.state='waiting' AND NEW.state='ready') EXECUTE FUNCTION resume_supervisor();

CREATE TABLE supervisor_summary (
    scope_id bigint,
    task_id bigint,
    follow_up_id bigint NOT NULL,
    PRIMARY KEY(scope_id,task_id),
    UNIQUE(scope_id,follow_up_id),
    FOREIGN KEY(scope_id,task_id) REFERENCES supervisor_plan ON DELETE CASCADE,
    FOREIGN KEY(scope_id,follow_up_id) REFERENCES task_message_follow_up ON DELETE CASCADE
);
ALTER TABLE supervisor_summary ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON supervisor_summary USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON supervisor_summary FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE FUNCTION request_summary(sid bigint, batch bigint) RETURNS void LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    prior record;
    instance bigint;
    goal bigint;
    child bigint;
    posted bigint;
    instruction text:='按显式跟进要求汇总本批已投递成果，列出来源。不得委派、写入或调用工具。';
BEGIN
    SELECT t.resource_id,t.version,r.conversation_id INTO prior
      FROM public.task_message_follow_up f
      JOIN public.task t ON (t.scope_id,t.task_id,t.attempt_no)=(f.scope_id,f.recipient_task_id,f.recipient_attempt_no)
      JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no)=(t.scope_id,t.root_id,t.revision_no)
      JOIN public.supervisor_plan p ON (p.scope_id,p.task_id)=(t.scope_id,t.task_id)
      WHERE (f.scope_id,f.follow_up_id)=(sid,batch) AND f.consumed_at IS NULL
        AND NOT p.autonomous AND t.state='done' AND r.state='done'
        AND public.inbox_task_available(sid,t.task_id) FOR UPDATE OF f;
    IF NOT FOUND OR EXISTS (SELECT FROM public.supervisor_summary WHERE (scope_id,follow_up_id)=(sid,batch))
      THEN RETURN; END IF;
    INSERT INTO public.chat_instance(scope_id,conversation_id,resource_id,version)
        VALUES(sid,prior.conversation_id,prior.resource_id,prior.version) RETURNING instance_id INTO instance;
    INSERT INTO public.root_task(scope_id,conversation_id,instance_id)
        VALUES(sid,prior.conversation_id,instance) RETURNING root_id INTO goal;
    INSERT INTO public.revision(scope_id,root_id,revision_no,input_hash,message,effort)
        VALUES(sid,goal,1,sha256(convert_to('summary:'||batch,'UTF8')),instruction,'default');
    INSERT INTO public.task(scope_id,root_id,revision_no,resource_id,version)
        VALUES(sid,goal,1,prior.resource_id,prior.version) RETURNING task_id INTO child;
    INSERT INTO public.attempt(scope_id,task_id,attempt_no) VALUES(sid,child,1);
    INSERT INTO public.supervisor_summary VALUES(sid,child,batch);
    INSERT INTO public.read_only_goal VALUES(sid,goal);
    INSERT INTO public.event(scope_id,task_id,attempt_no,kind) VALUES(sid,child,1,'task.submitted') RETURNING event_id INTO posted;
    INSERT INTO public.outbox(scope_id,task_id,attempt_no,action,action_version,event_id)
       VALUES(sid,child,1,'dispatch','v1:1:0',posted);
    PERFORM pg_notify('aet_queue','');
END $$;
REVOKE ALL ON FUNCTION request_summary(bigint,bigint) FROM PUBLIC;

CREATE FUNCTION queue_summary() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF TG_TABLE_NAME='task_message_delivery' THEN
        PERFORM public.request_summary(NEW.scope_id,NEW.follow_up_id);
    ELSE
        PERFORM public.request_summary(f.scope_id,f.follow_up_id)
          FROM public.task_message_follow_up f JOIN public.task t
            ON (t.scope_id,t.task_id,t.attempt_no)=(f.scope_id,f.recipient_task_id,f.recipient_attempt_no)
          WHERE (t.scope_id,t.root_id,t.revision_no)=(NEW.scope_id,NEW.root_id,NEW.revision_no)
            AND f.consumed_at IS NULL;
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION queue_summary() FROM PUBLIC;
CREATE TRIGGER request_summary_after_delivery AFTER UPDATE OF follow_up_id ON task_message_delivery
    FOR EACH ROW WHEN (OLD.follow_up_id IS NULL AND NEW.follow_up_id IS NOT NULL) EXECUTE FUNCTION queue_summary();
CREATE TRIGGER request_summary_after_done AFTER UPDATE OF state ON root_task
    FOR EACH ROW WHEN (NEW.state='done') EXECUTE FUNCTION queue_summary();

CREATE FUNCTION read_summary(sid bigint, tid bigint) RETURNS TABLE(source bigint, event_no bigint, answer text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE batch bigint;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint THEN RETURN; END IF;
    SELECT follow_up_id INTO batch FROM public.supervisor_summary WHERE (scope_id,task_id)=(sid,tid);
    IF NOT FOUND THEN RETURN; END IF;
    UPDATE public.task_message_follow_up SET consumed_at=clock_timestamp()
       WHERE (scope_id,follow_up_id)=(sid,batch) AND consumed_at IS NULL;
    RETURN QUERY
        SELECT m.source_task_id,m.source_event_id,o.body FROM public.task_message_delivery d
          JOIN public.task_message m USING(scope_id,source_event_id)
          JOIN public.expert_output o ON (o.scope_id,o.task_id,o.attempt_no,o.event_id)=
                (m.scope_id,m.source_task_id,m.source_attempt_no,m.source_event_id)
          JOIN public.task_message_subscription s ON (s.scope_id,s.source_task_id,s.source_attempt_no,s.recipient_task_id,s.recipient_attempt_no)=
                (d.scope_id,m.source_task_id,m.source_attempt_no,d.recipient_task_id,d.recipient_attempt_no)
          WHERE (d.scope_id,d.follow_up_id)=(sid,batch) AND m.kind='result' AND s.mode='follow'
            AND public.inbox_task_available(sid,m.source_task_id) AND public.inbox_task_available(sid,d.recipient_task_id)
          ORDER BY m.source_event_id;
END $$;
REVOKE ALL ON FUNCTION read_summary(bigint,bigint) FROM PUBLIC;

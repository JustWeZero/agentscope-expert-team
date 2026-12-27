CREATE TABLE chat_instance (
    scope_id bigint,
    instance_id bigint GENERATED ALWAYS AS IDENTITY,
    conversation_id bigint NOT NULL,
    resource_id bigint NOT NULL,
    version integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope_id,instance_id),
    UNIQUE (scope_id,conversation_id,instance_id),
    FOREIGN KEY (scope_id,conversation_id) REFERENCES conversation ON DELETE CASCADE,
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES resource_version
);
CREATE INDEX matching_chat_instance ON chat_instance(scope_id,conversation_id,resource_id,version,instance_id DESC);
CREATE TRIGGER fixed BEFORE UPDATE ON chat_instance FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE chat_instance ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON chat_instance USING (
    EXISTS (SELECT FROM conversation c WHERE (c.scope_id,c.conversation_id)=(chat_instance.scope_id,chat_instance.conversation_id)
        AND c.trial_id IS NULL)
);

CREATE FUNCTION instance_target_kind(sid bigint,rid bigint,ver integer) RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT t.kind FROM public.chat_target t
    WHERE (t.scope_id,t.resource_id,t.version)=(sid,rid,ver)
      AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
$$;
REVOKE ALL ON FUNCTION instance_target_kind(bigint,bigint,integer) FROM PUBLIC;
ALTER TABLE root_task ADD COLUMN instance_id bigint,
    ADD FOREIGN KEY (scope_id,conversation_id,instance_id)
        REFERENCES chat_instance(scope_id,conversation_id,instance_id);
CREATE INDEX instance_roots ON root_task(scope_id,instance_id,root_id DESC) WHERE instance_id IS NOT NULL;
CREATE UNIQUE INDEX one_active_instance_root ON root_task(scope_id,instance_id)
    WHERE instance_id IS NOT NULL AND state IN ('active','waiting');

CREATE TABLE revision_input_source (
    scope_id bigint,
    root_id bigint,
    revision_no integer,
    source_revision integer NOT NULL CHECK (source_revision < revision_no),
    PRIMARY KEY (scope_id,root_id,revision_no),
    FOREIGN KEY (scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE,
    FOREIGN KEY (scope_id,root_id,source_revision) REFERENCES revision ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON revision_input_source FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE revision_input_source ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON revision_input_source USING (
    EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.root_id)=(revision_input_source.scope_id,revision_input_source.root_id)
        AND r.instance_id IS NOT NULL)
);

CREATE TABLE instance_retry (
    scope_id bigint,
    task_id bigint,
    attempt_no integer CHECK (attempt_no>1),
    root_id bigint NOT NULL,
    request_id uuid NOT NULL UNIQUE,
    PRIMARY KEY (scope_id,task_id,attempt_no),
    FOREIGN KEY (scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY (scope_id,root_id) REFERENCES root_task ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,request_id) REFERENCES model_call(scope_id,task_id,request_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON instance_retry FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE instance_retry ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON instance_retry USING (
    EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.root_id)=(instance_retry.scope_id,instance_retry.root_id)
        AND r.instance_id IS NOT NULL)
);

-- Only a sealed initial request proven to have failed before sending can seed an attempt.
CREATE FUNCTION retryable_initial(sid bigint, tid bigint, number integer) RETURNS TABLE(request_id uuid,request_no integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT m.request_id,m.request_no FROM public.model_call m
    JOIN public.task t USING(scope_id,task_id,attempt_no,revision_no)
    JOIN public.root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN public.conversation c USING(scope_id,conversation_id)
    WHERE (m.scope_id,m.task_id,m.attempt_no)=(sid,tid,number)
      AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND EXISTS (SELECT FROM public.membership u WHERE u.scope_id=sid AND u.enabled)
      AND c.trial_id IS NULL AND r.instance_id IS NOT NULL
      AND t.state='failed' AND r.state='failed' AND m.purpose='initial' AND m.step_no=1
      AND m.retry_safe AND m.outcome='pre_send_unavailable' AND m.finished_at IS NOT NULL AND m.input_hash IS NOT NULL
      AND NOT EXISTS (SELECT FROM public.model_call x WHERE (x.scope_id,x.task_id,x.attempt_no)=(sid,tid,number)
          AND x.request_id<>m.request_id)
      AND NOT EXISTS (SELECT FROM public.checkpoint x WHERE (x.scope_id,x.task_id,x.attempt_no)=(sid,tid,number))
      AND NOT EXISTS (SELECT FROM public.operation x WHERE (x.scope_id,x.task_id,x.attempt_no)=(sid,tid,number))
      AND EXISTS (SELECT FROM public.execution_budget b WHERE (b.scope_id,b.task_id)=(sid,tid)
          AND b.used<b.max_steps AND coalesce(b.stopped_at,clock_timestamp())-b.started_at<b.active_ms*interval '1 ms')
$$;
REVOKE ALL ON FUNCTION retryable_initial(bigint,bigint,integer) FROM PUBLIC;

CREATE OR REPLACE FUNCTION guard_root() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF OLD.state='failed' AND NEW.state='active' AND OLD.instance_id IS NOT NULL
       AND (NEW.revision_no,NEW.stop_epoch)=(OLD.revision_no,OLD.stop_epoch)
       AND EXISTS (SELECT FROM instance_retry retry JOIN task t USING(scope_id,task_id)
           JOIN LATERAL retryable_initial(t.scope_id,t.task_id,t.attempt_no) safe USING(request_id)
           WHERE (retry.scope_id,retry.root_id,retry.attempt_no)=(OLD.scope_id,OLD.root_id,t.attempt_no+1)) THEN
        RETURN NEW;
    END IF;
    IF OLD.state NOT IN ('active','waiting')
        OR NEW.revision_no NOT BETWEEN OLD.revision_no AND OLD.revision_no + 1
        OR NEW.stop_epoch < OLD.stop_epoch
        OR (NEW.state = 'cancelled' AND NEW.stop_epoch = OLD.stop_epoch) THEN
        RAISE EXCEPTION 'invalid root transition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;

DROP INDEX terminal_event;
CREATE UNIQUE INDEX terminal_event ON event(scope_id,task_id,attempt_no)
    WHERE kind IN ('task.done','task.failed','task.cancelled');

DO $$
DECLARE
    rule record;
    updated text;
BEGIN
    FOR rule IN SELECT conname,pg_get_expr(conbin,conrelid) AS expression FROM pg_constraint
                WHERE conrelid='model_call'::regclass AND contype='c'
                  AND (conname='model_call_outcome_check' OR pg_get_expr(conbin,conrelid) LIKE '%retry_safe%') LOOP
        EXECUTE format('ALTER TABLE model_call DROP CONSTRAINT %I',rule.conname);
        updated := replace(rule.expression,'''credential_unavailable''',
            CASE WHEN rule.conname='model_call_outcome_check' THEN '''credential_unavailable'', ''pre_send_unavailable'''
                 ELSE '''pre_send_unavailable''' END);
        IF rule.conname<>'model_call_outcome_check' THEN
            updated := format('(%s) OR (%s)',rule.expression,updated);
        END IF;
        EXECUTE format('ALTER TABLE model_call ADD CONSTRAINT %I CHECK (%s)',rule.conname,updated);
    END LOOP;
END $$;

ALTER TABLE execution_budget ADD COLUMN carried_steps integer NOT NULL DEFAULT 0 CHECK(carried_steps BETWEEN 0 AND used);
CREATE TRIGGER resume_attempt_clock AFTER UPDATE OF state ON task FOR EACH ROW
    WHEN (OLD.state='ready' AND NEW.state='running')
    EXECUTE FUNCTION continue_active_clock();

CREATE FUNCTION carry_revision_budget(sid bigint, prior_id bigint, new_id bigint) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    INSERT INTO public.execution_budget(scope_id,task_id,max_steps,active_ms,started_at,stopped_at,used,carried_steps)
    SELECT b.scope_id,n.task_id,b.max_steps,b.active_ms,
           b.started_at+(clock_timestamp()-coalesce(b.stopped_at,clock_timestamp())),clock_timestamp(),b.used,b.used
    FROM public.execution_budget b JOIN public.task p USING(scope_id,task_id)
    JOIN public.task n ON (n.scope_id,n.root_id,n.revision_no)=(p.scope_id,p.root_id,p.revision_no+1)
    WHERE (b.scope_id,b.task_id,n.task_id)=(sid,prior_id,new_id)
      AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND EXISTS (SELECT FROM public.membership m WHERE m.scope_id=sid AND m.enabled)
$$;
REVOKE ALL ON FUNCTION carry_revision_budget(bigint,bigint,bigint) FROM PUBLIC;

CREATE TABLE instance_input (
    scope_id bigint,
    input_id bigint GENERATED ALWAYS AS IDENTITY,
    root_id bigint NOT NULL,
    task_id bigint NOT NULL,
    revision_no integer NOT NULL,
    attempt_no integer NOT NULL,
    stop_epoch bigint NOT NULL,
    kind text NOT NULL CHECK (kind IN ('guide','follow_up')),
    message text NOT NULL CHECK (length(btrim(message)) BETWEEN 1 AND 32000),
    key_hash digest256 NOT NULL,
    input_hash digest256 NOT NULL,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','applied','discarded')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    applied_request_id uuid,
    child_root_id bigint,
    PRIMARY KEY (scope_id,input_id),
    UNIQUE (scope_id,kind,key_hash),
    FOREIGN KEY (scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,applied_request_id) REFERENCES model_call(scope_id,task_id,request_id),
    FOREIGN KEY (scope_id,child_root_id) REFERENCES root_task ON DELETE SET NULL (child_root_id),
    CHECK ((applied_request_id IS NOT NULL)=(kind='guide' AND state='applied')),
    CHECK (child_root_id IS NULL OR (kind='follow_up' AND state='applied'))
);
CREATE UNIQUE INDEX instance_one_follow_up ON instance_input(scope_id,root_id)
    WHERE kind='follow_up' AND state='queued';
CREATE INDEX instance_inputs_root ON instance_input(scope_id,root_id,input_id);
CREATE TRIGGER fixed BEFORE UPDATE ON instance_input FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('state','applied_request_id','child_root_id');
ALTER TABLE instance_input ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON instance_input USING (
    EXISTS (SELECT FROM root_task r WHERE (r.scope_id,r.root_id)=(instance_input.scope_id,instance_input.root_id)
        AND r.instance_id IS NOT NULL)
);

CREATE OR REPLACE VIEW scheduler_waiting AS
    SELECT m.org_id,m.workspace_id,t.ready_at
    FROM task t JOIN membership m USING(scope_id)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN resource_version v USING(scope_id,resource_id,version)
    WHERE t.state='ready' AND m.enabled AND r.state='active' AND v.revoked_at IS NULL
    UNION ALL
    SELECT m.org_id,m.workspace_id,q.created_at
    FROM instance_input q JOIN membership m USING(scope_id)
    JOIN task t USING(scope_id,task_id,attempt_no,root_id,revision_no,stop_epoch)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN resource_version v USING(scope_id,resource_id,version)
    WHERE q.kind='follow_up' AND q.state='queued' AND m.enabled
      AND r.state IN ('active','waiting') AND v.revoked_at IS NULL;

CREATE FUNCTION record_instance_input() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF TG_OP='INSERT' OR NEW.state<>OLD.state THEN
        INSERT INTO public.event(scope_id,task_id,attempt_no,kind)
            VALUES(NEW.scope_id,NEW.task_id,NEW.attempt_no,'input.'||NEW.state);
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION record_instance_input() FROM PUBLIC;
CREATE TRIGGER record_instance_input AFTER INSERT OR UPDATE ON instance_input
    FOR EACH ROW EXECUTE FUNCTION record_instance_input();

CREATE FUNCTION finish_instance_inputs() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    next_input public.instance_input;
    prior public.task;
    child_root bigint;
    child_task bigint;
    event_number bigint;
BEGIN
    IF NEW.state='done' AND NEW.revision_no=OLD.revision_no AND NEW.stop_epoch=OLD.stop_epoch THEN
        SELECT t.* INTO prior FROM public.task t
        WHERE (t.scope_id,t.root_id,t.revision_no,t.stop_epoch,t.state)=
              (NEW.scope_id,NEW.root_id,NEW.revision_no,NEW.stop_epoch,'done');
        SELECT * INTO next_input FROM public.instance_input q
            WHERE (q.scope_id,q.root_id,q.revision_no,q.task_id,q.attempt_no,q.stop_epoch)=
                  (NEW.scope_id,NEW.root_id,NEW.revision_no,prior.task_id,prior.attempt_no,NEW.stop_epoch)
              AND q.kind='follow_up' AND q.state='queued' FOR UPDATE;
        IF FOUND AND EXISTS (SELECT FROM public.preset_release v
            WHERE (v.scope_id,v.resource_id,v.version)=(prior.scope_id,prior.resource_id,prior.version) AND v.available) THEN
            INSERT INTO public.root_task(scope_id,conversation_id,instance_id)
                VALUES(NEW.scope_id,NEW.conversation_id,NEW.instance_id) RETURNING root_id INTO child_root;
            INSERT INTO public.revision(scope_id,root_id,revision_no,input_hash,message,effort)
                SELECT NEW.scope_id,child_root,1,next_input.input_hash,next_input.message,effort
                FROM public.revision WHERE (scope_id,root_id,revision_no)=(NEW.scope_id,NEW.root_id,NEW.revision_no);
            INSERT INTO public.task(scope_id,root_id,revision_no,resource_id,version)
                VALUES(NEW.scope_id,child_root,1,prior.resource_id,prior.version) RETURNING task_id INTO child_task;
            INSERT INTO public.attempt(scope_id,task_id,attempt_no) VALUES(NEW.scope_id,child_task,1);
            INSERT INTO public.event(scope_id,task_id,attempt_no,kind) VALUES(NEW.scope_id,child_task,1,'task.submitted')
                RETURNING event_id INTO event_number;
            INSERT INTO public.outbox(scope_id,task_id,attempt_no,action,action_version,event_id)
                VALUES(NEW.scope_id,child_task,1,'dispatch','v1:1:0',event_number);
            UPDATE public.instance_input SET state='applied',child_root_id=child_root
                WHERE (scope_id,input_id)=(next_input.scope_id,next_input.input_id);
        END IF;
    END IF;
    UPDATE public.instance_input SET state='discarded'
        WHERE (scope_id,root_id)=(NEW.scope_id,NEW.root_id) AND state='queued';
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION finish_instance_inputs() FROM PUBLIC;
CREATE TRIGGER finish_instance_inputs AFTER UPDATE ON root_task FOR EACH ROW
    WHEN (OLD.instance_id IS NOT NULL AND (NEW.revision_no<>OLD.revision_no
        OR NEW.stop_epoch<>OLD.stop_epoch OR NEW.state IN ('done','failed','cancelled','partial')))
    EXECUTE FUNCTION finish_instance_inputs();

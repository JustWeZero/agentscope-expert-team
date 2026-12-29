CREATE TABLE execution_wait (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    wait_version integer CHECK (wait_version > 0),
    revision_no integer NOT NULL,
    root_id bigint NOT NULL,
    checkpoint_path text NOT NULL DEFAULT 'root' CHECK (checkpoint_path = 'root'),
    checkpoint_step integer NOT NULL,
    manifest_hash bytea NOT NULL CHECK (octet_length(manifest_hash) = 32),
    input_watermark bigint NOT NULL,
    remaining_steps integer NOT NULL CHECK (remaining_steps >= 0),
    remaining_ms bigint NOT NULL CHECK (remaining_ms >= 0),
    parked_epoch bigint NOT NULL CHECK (parked_epoch > 0),
    parked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ready_at timestamptz,
    resumed_epoch bigint CHECK (resumed_epoch > parked_epoch),
    PRIMARY KEY (scope_id,task_id,attempt_no,wait_version),
    FOREIGN KEY (scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,attempt_no,checkpoint_path,checkpoint_step)
        REFERENCES checkpoint ON DELETE CASCADE,
    CHECK (resumed_epoch IS NULL OR ready_at IS NOT NULL)
);
CREATE UNIQUE INDEX execution_wait_open ON execution_wait (scope_id,task_id,attempt_no)
    WHERE resumed_epoch IS NULL;

CREATE TABLE execution_child (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    parent_path text NOT NULL CHECK (parent_path = 'root'),
    child_path text NOT NULL CHECK (child_path ~ '^child_[0-9a-f]{48}$'),
    reply_id text NOT NULL,
    call_id text NOT NULL,
    job_id uuid UNIQUE REFERENCES external_job ON DELETE CASCADE,
    delivered_step integer CHECK (delivered_step > 0),
    delivered_wait_version integer CHECK (delivered_wait_version > 0),
    PRIMARY KEY (scope_id,task_id,attempt_no,child_path),
    UNIQUE (scope_id,task_id,attempt_no,parent_path,reply_id,call_id),
    FOREIGN KEY (scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);

CREATE TABLE execution_wait_item (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    wait_version integer,
    call_id text,
    kind text NOT NULL CHECK (kind IN ('question','job','yield')),
    question_id bigint,
    blocking boolean NOT NULL DEFAULT true,
    job_id uuid REFERENCES external_job ON DELETE CASCADE,
    PRIMARY KEY (scope_id,task_id,attempt_no,wait_version,call_id),
    FOREIGN KEY (scope_id,task_id,attempt_no,wait_version)
        REFERENCES execution_wait ON DELETE CASCADE,
    CHECK ((kind = 'question') = (question_id IS NOT NULL)),
    CHECK ((kind = 'job') = (job_id IS NOT NULL))
);

ALTER TABLE execution_wait ENABLE ROW LEVEL SECURITY;
ALTER TABLE execution_wait_item ENABLE ROW LEVEL SECURITY;
ALTER TABLE execution_child ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON execution_wait USING (
    scope_id = nullif(current_setting('app.scope_id',true),'')::bigint
    AND EXISTS (SELECT FROM task t WHERE (t.scope_id,t.task_id)=(execution_wait.scope_id,execution_wait.task_id)));
CREATE POLICY own ON execution_wait_item USING (
    scope_id = nullif(current_setting('app.scope_id',true),'')::bigint
    AND EXISTS (SELECT FROM execution_wait w WHERE (w.scope_id,w.task_id,w.attempt_no,w.wait_version)
        = (execution_wait_item.scope_id,execution_wait_item.task_id,execution_wait_item.attempt_no,execution_wait_item.wait_version)));
CREATE POLICY own ON execution_child USING (
    scope_id = nullif(current_setting('app.scope_id',true),'')::bigint
    AND EXISTS (SELECT FROM task t WHERE (t.scope_id,t.task_id)=(execution_child.scope_id,execution_child.task_id)));

CREATE FUNCTION execution_wait_ready(w execution_wait) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT EXISTS (SELECT FROM public.execution_wait_item i WHERE (i.scope_id,i.task_id,i.attempt_no,i.wait_version)
        =(w.scope_id,w.task_id,w.attempt_no,w.wait_version))
    AND NOT EXISTS (
        SELECT FROM public.execution_wait_item i
        LEFT JOIN public.question q ON (q.scope_id,q.root_id,q.revision_no,q.task_id,q.attempt_no,q.question_id)
            =(w.scope_id,w.root_id,w.revision_no,w.task_id,w.attempt_no,i.question_id)
            AND q.wait_version=w.wait_version
        LEFT JOIN public.external_job j ON (j.scope_id,j.task_id,j.attempt_no,j.revision_no,j.job_id)
            =(w.scope_id,w.task_id,w.attempt_no,w.revision_no,i.job_id)
        WHERE (i.scope_id,i.task_id,i.attempt_no,i.wait_version)
            =(w.scope_id,w.task_id,w.attempt_no,w.wait_version)
        AND i.blocking AND ((i.kind='question' AND q.answer IS NULL)
            OR (i.kind='job' AND coalesce(j.state,'missing') NOT IN
                ('succeeded','failed','remote_cancelled','timed_out','stopped')))
    )
$$;
REVOKE ALL ON FUNCTION execution_wait_ready(execution_wait) FROM PUBLIC;

CREATE FUNCTION wake_execution_wait(sid bigint,tid bigint,ano integer,wver integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    rid bigint;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint
        AND NOT (pg_has_role(session_user,'aet_scheduler','member') OR EXISTS (SELECT FROM pg_roles WHERE rolname=session_user AND rolsuper)) THEN
        RETURN false;
    END IF;
    SELECT t.root_id INTO rid
    FROM public.task t JOIN public.root_task r USING (scope_id,root_id,revision_no,stop_epoch)
    JOIN public.membership m USING (scope_id)
    JOIN public.resource_version v USING (scope_id,resource_id,version)
    WHERE (t.scope_id,t.task_id,t.attempt_no)=(sid,tid,ano)
      AND t.state='waiting' AND t.holder IS NULL AND m.enabled AND v.revoked_at IS NULL
      AND r.state IN ('waiting','active')
    FOR UPDATE OF t,r;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.execution_wait w SET ready_at=clock_timestamp()
    FROM public.task t
    WHERE (w.scope_id,w.task_id,w.attempt_no,w.wait_version)=(sid,tid,ano,wver)
      AND (t.scope_id,t.task_id,t.attempt_no,t.revision_no,t.lease_epoch)
        =(w.scope_id,w.task_id,w.attempt_no,w.revision_no,w.parked_epoch)
      AND w.ready_at IS NULL AND w.resumed_epoch IS NULL AND public.execution_wait_ready(w);
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.root_task SET state='active' WHERE (scope_id,root_id,state)=(sid,rid,'waiting');
    UPDATE public.task SET state='ready',ready_at=clock_timestamp() WHERE (scope_id,task_id)=(sid,tid);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION wake_execution_wait(bigint,bigint,integer,integer) FROM PUBLIC;

CREATE FUNCTION scan_execution_waits(batch_size integer) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    w record;
    resumed integer := 0;
BEGIN
    FOR w IN
        SELECT x.scope_id,x.task_id,x.attempt_no,x.wait_version
        FROM public.execution_wait x
        JOIN public.task t ON (t.scope_id,t.task_id,t.attempt_no,t.revision_no,t.lease_epoch)
            =(x.scope_id,x.task_id,x.attempt_no,x.revision_no,x.parked_epoch)
        JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no,r.stop_epoch)=(t.scope_id,t.root_id,t.revision_no,t.stop_epoch)
        JOIN public.membership m ON m.scope_id=t.scope_id
        JOIN public.resource_version v ON (v.scope_id,v.resource_id,v.version)=(t.scope_id,t.resource_id,t.version)
        WHERE x.ready_at IS NULL AND x.resumed_epoch IS NULL AND t.state='waiting'
          AND m.enabled AND v.revoked_at IS NULL AND r.state IN ('active','waiting')
          AND public.execution_wait_ready(x)
        ORDER BY x.parked_at,x.scope_id,x.task_id
        LIMIT greatest(0,least(batch_size,100))
        FOR UPDATE OF t SKIP LOCKED
    LOOP
        IF public.wake_execution_wait(w.scope_id,w.task_id,w.attempt_no,w.wait_version) THEN
            resumed := resumed + 1;
        END IF;
    END LOOP;
    RETURN resumed;
END $$;
REVOKE ALL ON FUNCTION scan_execution_waits(integer) FROM PUBLIC;

CREATE OR REPLACE FUNCTION redispatch_answer() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF EXISTS (SELECT FROM public.execution_wait w WHERE (w.scope_id,w.task_id,w.attempt_no,w.parked_epoch)
        =(NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.lease_epoch)
        AND w.ready_at IS NOT NULL AND w.resumed_epoch IS NULL)
    OR EXISTS (SELECT FROM public.question q WHERE q.scope_id=NEW.scope_id
        AND q.task_id=NEW.task_id AND q.attempt_no=NEW.attempt_no AND q.answer IS NOT NULL)
    THEN
        WITH prior AS (
            DELETE FROM public.outbox WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
              AND attempt_no=NEW.attempt_no AND action='dispatch' AND consumed_at IS NOT NULL
            RETURNING scope_id,task_id,attempt_no,action,action_version,event_id
        )
        INSERT INTO public.outbox(scope_id,task_id,attempt_no,action,action_version,event_id)
        SELECT * FROM prior;
        PERFORM pg_notify('aet_queue','');
    END IF;
    RETURN NEW;
END $$;

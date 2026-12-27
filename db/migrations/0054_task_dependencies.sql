-- A server-issued action is scoped to one revision and one parent attempt.
-- Proposals cannot name a connection, instance, or permission ceiling.
CREATE TABLE delegation_batch (
    scope_id bigint,
    root_id bigint,
    revision_no integer NOT NULL,
    action_id nonempty,
    parent_id bigint NOT NULL,
    parent_attempt integer NOT NULL,
    request_hash digest256 NOT NULL,
    PRIMARY KEY(scope_id,root_id,revision_no,action_id),
    FOREIGN KEY(scope_id,root_id,revision_no,parent_id)
        REFERENCES task(scope_id,root_id,revision_no,task_id) ON DELETE CASCADE,
    FOREIGN KEY(scope_id,parent_id,parent_attempt) REFERENCES attempt ON DELETE CASCADE
);

CREATE TABLE delegation_step (
    scope_id bigint,
    task_id bigint,
    root_id bigint NOT NULL,
    revision_no integer NOT NULL,
    action_id nonempty NOT NULL,
    position integer NOT NULL CHECK(position BETWEEN 1 AND 32),
    inputs jsonb NOT NULL CHECK(jsonb_typeof(inputs)='object'),
    writes text[] NOT NULL,
    replaces bigint,
    replaced_attempt integer,
    PRIMARY KEY(scope_id,task_id),
    UNIQUE(scope_id,root_id,revision_no,action_id,position),
    UNIQUE(scope_id,replaces,replaced_attempt),
    CHECK((replaces IS NULL)=(replaced_attempt IS NULL) AND task_id<>replaces),
    FOREIGN KEY(scope_id,root_id,revision_no,action_id) REFERENCES delegation_batch ON DELETE CASCADE,
    FOREIGN KEY(scope_id,root_id,revision_no,task_id)
        REFERENCES task(scope_id,root_id,revision_no,task_id) ON DELETE CASCADE,
    FOREIGN KEY(scope_id,root_id,revision_no,replaces)
        REFERENCES task(scope_id,root_id,revision_no,task_id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY(scope_id,replaces,replaced_attempt) REFERENCES attempt DEFERRABLE INITIALLY DEFERRED
);

-- The graph edge provides the scope/root/revision FK; the barrier adds exact
-- attempts and the distinction between starting and publishing.
CREATE TABLE task_barrier (
    scope_id bigint,
    source_id bigint,
    target_id bigint,
    kind text NOT NULL DEFAULT 'depends' CHECK(kind='depends'),
    source_attempt integer NOT NULL,
    target_attempt integer NOT NULL,
    phase text NOT NULL CHECK(phase IN ('start_after','submit_after')),
    PRIMARY KEY(scope_id,source_id,target_id),
    FOREIGN KEY(scope_id,source_id,target_id,kind)
        REFERENCES task_edge(scope_id,source_id,target_id,kind) ON DELETE CASCADE,
    FOREIGN KEY(scope_id,source_id,source_attempt) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY(scope_id,target_id,target_attempt) REFERENCES attempt ON DELETE CASCADE
);
CREATE INDEX target_barriers ON task_barrier(scope_id,target_id);
CREATE TABLE delegation_wait (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    phase text CHECK(phase IN ('start_after','submit_after')),
    released_at timestamptz,
    PRIMARY KEY(scope_id,task_id,attempt_no,phase),
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);
DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['delegation_batch','delegation_step','task_barrier','delegation_wait'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',rel);
        EXECUTE format('CREATE POLICY own ON %I USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled))',rel);
        IF rel<>'delegation_wait' THEN
            EXECUTE format('CREATE TRIGGER fixed BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION fixed_fields()',rel);
        END IF;
    END LOOP;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON delegation_wait FOR EACH ROW EXECUTE FUNCTION fixed_fields('released_at');

CREATE FUNCTION barrier_status(sid bigint,tid bigint,number integer,phase_name text)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE verdict text;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint OR
       phase_name NOT IN ('start_after','submit_after') THEN RETURN 'blocked'; END IF;
    IF NOT EXISTS (SELECT FROM public.task_barrier WHERE scope_id=sid AND target_id=tid
                   AND (phase_name='submit_after' OR phase='start_after')) THEN RETURN 'ready'; END IF;
    SELECT CASE
        WHEN bool_or(b.target_attempt<>number OR t.attempt_no<>b.source_attempt OR p.available IS NOT TRUE
            OR t.state IN ('failed','cancelled') OR (t.state='done' AND NOT EXISTS (
                SELECT FROM public.event e JOIN public.expert_output o USING(scope_id,task_id,attempt_no,event_id)
                WHERE (e.scope_id,e.task_id,e.attempt_no)=(sid,t.task_id,b.source_attempt)
                  AND e.kind='task.done' AND o.body IS NOT NULL AND o.final_request_id IS NOT NULL)))
        THEN 'blocked'
        WHEN bool_or(t.state<>'done') THEN 'waiting'
        ELSE 'ready' END INTO verdict
    FROM public.task_barrier b JOIN public.task t ON (t.scope_id,t.task_id)=(b.scope_id,b.source_id)
    LEFT JOIN public.preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
    WHERE (b.scope_id,b.target_id)=(sid,tid) AND (phase_name='submit_after' OR b.phase='start_after');
    RETURN verdict;
END $$;
REVOKE ALL ON FUNCTION barrier_status(bigint,bigint,integer,text) FROM PUBLIC;

-- Lease checks alone do not permit a dependent write. A stale predecessor
-- attempt cannot become evidence for an already approved branch.
CREATE FUNCTION require_barrier() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE tid bigint; n integer; phase_name text:='submit_after';
BEGIN
    IF TG_TABLE_NAME='work_version' THEN tid:=NEW.writer_task;
    ELSE tid:=NEW.task_id; END IF;
    IF tid IS NULL OR NOT EXISTS (SELECT FROM public.task_barrier
            WHERE scope_id=NEW.scope_id AND target_id=tid) THEN RETURN NEW; END IF;
    IF TG_TABLE_NAME='task' THEN
        n:=NEW.attempt_no;
        IF NEW.state='running' THEN phase_name:='start_after'; END IF;
    ELSE
        SELECT attempt_no INTO n FROM public.task WHERE scope_id=NEW.scope_id AND task_id=tid;
    END IF;
    IF public.barrier_status(NEW.scope_id,tid,n,phase_name)<>'ready' THEN
        RAISE EXCEPTION 'unfinished dependency' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION require_barrier() FROM PUBLIC;
CREATE TRIGGER ensure_barrier BEFORE UPDATE OF state ON task FOR EACH ROW
    WHEN (NEW.state IN ('running','done')) EXECUTE FUNCTION require_barrier();
CREATE TRIGGER ensure_barrier BEFORE INSERT ON event FOR EACH ROW
    WHEN (NEW.kind='task.done') EXECUTE FUNCTION require_barrier();
CREATE TRIGGER ensure_barrier BEFORE INSERT ON intent FOR EACH ROW EXECUTE FUNCTION require_barrier();
CREATE TRIGGER ensure_barrier BEFORE INSERT ON operation FOR EACH ROW EXECUTE FUNCTION require_barrier();
CREATE TRIGGER ensure_barrier BEFORE INSERT ON work_version FOR EACH ROW
    WHEN (NEW.writer_task IS NOT NULL) EXECUTE FUNCTION require_barrier();
CREATE TRIGGER ensure_barrier BEFORE INSERT ON capability_dispatch FOR EACH ROW EXECUTE FUNCTION require_barrier();

-- Run after the terminal event is sealed. A whole-revision cancellation has
-- retired its waiters by then and cannot accidentally revive them.
CREATE FUNCTION wake_dependents() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE waiter record; outcome text;
BEGIN
    IF NOT EXISTS (SELECT FROM public.task_barrier WHERE scope_id=NEW.scope_id AND source_id=NEW.task_id)
       THEN RETURN NULL; END IF;
    FOR waiter IN
        SELECT t.scope_id,t.task_id,t.attempt_no,t.revision_no,t.stop_epoch,w.phase
        FROM public.task_barrier b JOIN public.task t ON (t.scope_id,t.task_id,t.attempt_no)=
             (b.scope_id,b.target_id,b.target_attempt)
        JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no,r.stop_epoch)=
             (t.scope_id,t.root_id,t.revision_no,t.stop_epoch)
        JOIN public.delegation_wait w ON (w.scope_id,w.task_id,w.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
        WHERE (b.scope_id,b.source_id)=(NEW.scope_id,NEW.task_id) AND t.state='waiting' AND r.state='active'
          AND w.released_at IS NULL ORDER BY t.task_id FOR UPDATE OF t,w
    LOOP
        outcome:=public.barrier_status(waiter.scope_id,waiter.task_id,waiter.attempt_no,waiter.phase);
        IF outcome='waiting' THEN CONTINUE; END IF;
        IF outcome='blocked' THEN
            UPDATE public.task SET state='failed' WHERE scope_id=waiter.scope_id AND task_id=waiter.task_id;
            INSERT INTO public.event(scope_id,task_id,attempt_no,kind)
                VALUES(waiter.scope_id,waiter.task_id,waiter.attempt_no,'task.failed');
            CONTINUE;
        END IF;
        UPDATE public.delegation_wait SET released_at=clock_timestamp()
          WHERE (scope_id,task_id,attempt_no,phase)=(waiter.scope_id,waiter.task_id,waiter.attempt_no,waiter.phase);
        UPDATE public.task SET state='ready',ready_at=clock_timestamp()
          WHERE scope_id=waiter.scope_id AND task_id=waiter.task_id;
        DELETE FROM public.outbox WHERE (scope_id,task_id,attempt_no)=(waiter.scope_id,waiter.task_id,waiter.attempt_no)
             AND action='dispatch' AND consumed_at IS NOT NULL;
        INSERT INTO public.outbox(scope_id,task_id,attempt_no,event_id,action,action_version)
            SELECT scope_id,task_id,attempt_no,event_id,'dispatch',concat('v1:',waiter.revision_no,':',waiter.stop_epoch)
            FROM public.event WHERE (scope_id,task_id,attempt_no)=(waiter.scope_id,waiter.task_id,waiter.attempt_no)
              AND kind='task.submitted' ORDER BY event_id DESC LIMIT 1 ON CONFLICT DO NOTHING;
        PERFORM pg_notify('aet_queue','');
    END LOOP;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION wake_dependents() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER dependencies AFTER UPDATE OF state ON task DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.state IN ('done','failed','cancelled')) EXECUTE FUNCTION wake_dependents();

-- Existing encrypted checkpoints may still contain a paired step/time balance.
-- Keep those columns for validation only. Newly charged steps have no ceiling.
ALTER TABLE execution_budget
    ALTER COLUMN max_steps DROP NOT NULL,
    ALTER COLUMN active_ms DROP NOT NULL,
    DROP CONSTRAINT execution_budget_check,
    ADD CHECK (used >= 1);
ALTER TABLE execution_wait
    ALTER COLUMN remaining_steps DROP NOT NULL,
    ALTER COLUMN remaining_ms DROP NOT NULL;

-- A plan may enqueue more tasks than can run simultaneously.
ALTER TABLE delegation_step DROP CONSTRAINT delegation_step_position_check,
    ADD CHECK (position > 0);

ALTER TABLE team_budget ALTER COLUMN attempt_seconds DROP NOT NULL,
    ALTER COLUMN active_seconds DROP NOT NULL;
ALTER TABLE team_budget DISABLE TRIGGER fixed;
UPDATE team_budget SET parallel=4,depth=1,attempt_seconds=NULL,active_seconds=NULL;
ALTER TABLE team_budget ENABLE TRIGGER fixed;
ALTER TABLE team_budget ADD CONSTRAINT team_execution_policy
    CHECK (parallel=4 AND depth=1 AND attempt_seconds IS NULL AND active_seconds IS NULL);

-- Immutable releases can still feed their legacy JSON into freeze_supervisor.
CREATE FUNCTION normalize_team_policy() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$
BEGIN
    NEW.parallel:=4;
    NEW.depth:=1;
    NEW.attempt_seconds:=NULL;
    NEW.active_seconds:=NULL;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION normalize_team_policy() FROM PUBLIC;
CREATE TRIGGER normalize_team_policy BEFORE INSERT ON team_budget
    FOR EACH ROW EXECUTE FUNCTION normalize_team_policy();

CREATE OR REPLACE FUNCTION retryable_initial(sid bigint, tid bigint, number integer) RETURNS TABLE(request_id uuid,request_no integer)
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
      AND EXISTS (SELECT FROM public.execution_budget b WHERE (b.scope_id,b.task_id)=(sid,tid))
$$;

CREATE OR REPLACE FUNCTION team_clock_status(sid bigint,tid bigint)
RETURNS TABLE(reason text,goal_remaining_ms bigint,attempt_remaining_ms bigint,queue_remaining_ms bigint)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    job public.task;
    budget public.team_budget;
    instant timestamptz := public.team_now();
    busy integer;
    queued_since timestamptz;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint OR NOT EXISTS (
        SELECT FROM public.membership WHERE scope_id=sid AND enabled) THEN RETURN; END IF;
    SELECT * INTO job FROM public.task WHERE (scope_id,task_id)=(sid,tid);
    SELECT * INTO budget FROM public.team_budget WHERE (scope_id,root_id)=(sid,job.root_id);
    IF NOT FOUND THEN RETURN; END IF;
    -- Keep the two legacy remaining-time outputs NULL.
    IF job.state='ready' THEN
        SELECT began_at INTO queued_since FROM public.team_interval WHERE (scope_id,task_id)=(sid,tid) AND ended_at IS NULL;
    ELSIF job.state='running' AND job.due<=instant THEN
        queued_since := job.due;
    END IF;
    queue_remaining_ms := budget.queue_seconds*1000-greatest(0,floor(extract(epoch FROM instant-queued_since)*1000)::bigint);
    IF queued_since IS NOT NULL AND queue_remaining_ms<=0 THEN reason:='queue';
    ELSIF queued_since IS NOT NULL THEN
        SELECT count(*) INTO busy FROM public.task t
        WHERE (t.scope_id,t.root_id,t.state)=(sid,job.root_id,'running') AND t.due>instant;
        IF busy>=budget.parallel THEN reason:='parallel'; END IF;
    END IF;
    RETURN NEXT;
END $$;

CREATE OR REPLACE FUNCTION team_clip_lease() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    budget record;
BEGIN
    SELECT * INTO budget FROM public.team_clock_status(NEW.scope_id,NEW.task_id);
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF budget.reason IS NOT NULL THEN
        RAISE EXCEPTION 'team budget prevents dispatch' USING ERRCODE='23514',CONSTRAINT='team_dispatch_budget';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION inbox_enqueue(sid bigint, delivery bigint) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    pending public.task_message_delivery;
    batch bigint;
    span interval;
    assigned timestamptz;
BEGIN
    SELECT d.* INTO pending FROM public.task_message_delivery d
    JOIN public.task_message m USING(scope_id,source_event_id)
    JOIN public.task_message_subscription s USING(scope_id,source_task_id,source_attempt_no,recipient_task_id,recipient_attempt_no)
    JOIN public.task t ON (t.scope_id,t.task_id,t.attempt_no)=(d.scope_id,d.recipient_task_id,d.recipient_attempt_no)
    JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no,r.stop_epoch)=(t.scope_id,t.root_id,t.revision_no,t.stop_epoch)
    WHERE (d.scope_id,d.delivery_id)=(sid,delivery) AND d.follow_up_id IS NULL AND d.read_at IS NULL AND s.mode='follow'
      AND m.kind='result' AND public.inbox_task_available(sid,m.source_task_id)
      AND public.inbox_task_available(sid,d.recipient_task_id)
    FOR UPDATE OF d;
    IF NOT FOUND THEN RETURN; END IF;

    -- The recipient's completion trigger and its first delivery cannot both miss
    -- each other. Only read-only supervisors have a time-bounded follow-up window.
    SELECT interval '60 seconds'
      INTO span FROM public.supervisor_plan p JOIN public.task t USING(scope_id,task_id)
      JOIN public.root_task r USING(scope_id,root_id,revision_no,stop_epoch)
      WHERE (p.scope_id,p.task_id,t.attempt_no)=(sid,pending.recipient_task_id,pending.recipient_attempt_no)
        AND NOT p.autonomous FOR SHARE OF r FOR NO KEY UPDATE OF p;
    assigned:=clock_timestamp();
    IF span IS NOT NULL THEN
        UPDATE public.task_message_follow_up SET sealed_at=assigned
          WHERE (scope_id,recipient_task_id,recipient_attempt_no)=(sid,pending.recipient_task_id,pending.recipient_attempt_no)
            AND sealed_at IS NULL AND consumed_at IS NULL AND created_at+span<=assigned;
    END IF;
    INSERT INTO public.task_message_follow_up(scope_id,recipient_task_id,recipient_attempt_no,created_at)
        VALUES(sid,pending.recipient_task_id,pending.recipient_attempt_no,assigned)
        ON CONFLICT(scope_id,recipient_task_id,recipient_attempt_no) WHERE consumed_at IS NULL AND sealed_at IS NULL
            DO UPDATE SET recipient_task_id=excluded.recipient_task_id RETURNING follow_up_id INTO batch;
    UPDATE public.task_message_delivery SET follow_up_id=batch,batched_at=assigned
        WHERE (scope_id,delivery_id)=(sid,delivery);
END $$;

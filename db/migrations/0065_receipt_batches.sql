-- Legacy rows have no measured times. Assign new receipts to a batch immediately,
-- without holding a worker or a transaction open for the rest of the window.
ALTER TABLE supervisor_receipt
    ADD COLUMN received_at timestamptz,
    ADD COLUMN batch_started_at timestamptz,
    ADD COLUMN batched_at timestamptz;

CREATE OR REPLACE FUNCTION deliver_supervisor_receipt() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE parent_id bigint; arrived timestamptz; opened timestamptz; assigned timestamptz;
BEGIN
    -- Use the same root lock as the supervisor's lease transaction. In particular,
    -- do not allocate sequence numbers before a competing delivery has committed.
    SELECT e.source_id INTO parent_id
      FROM public.task_edge e JOIN public.supervisor_plan p
        ON (p.scope_id,p.task_id)=(e.scope_id,e.source_id)
      JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no)=(e.scope_id,e.root_id,e.revision_no)
      WHERE (e.scope_id,e.target_id,e.kind)=(NEW.scope_id,NEW.task_id,'delegate')
        AND p.autonomous AND r.state='active' AND r.stop_epoch=NEW.stop_epoch
      FOR UPDATE OF r;
    IF NOT FOUND THEN RETURN NULL; END IF;

    arrived:=clock_timestamp();
    SELECT a.batch_started_at INTO opened
      FROM public.supervisor_receipt a JOIN public.task t USING(scope_id,task_id)
      WHERE (a.scope_id,a.task_id,t.state)=(NEW.scope_id,parent_id,'ready')
        AND a.batch_started_at>=t.ready_at
      ORDER BY a.receipt_no DESC LIMIT 1;
    assigned:=clock_timestamp();
    IF assigned-opened>interval '300 ms' THEN opened:=NULL; END IF;
    INSERT INTO public.supervisor_receipt(scope_id,task_id,child_id,attempt_no,state,
                                          received_at,batch_started_at,batched_at)
        VALUES(NEW.scope_id,parent_id,NEW.task_id,NEW.attempt_no,NEW.state,
               arrived,coalesce(opened,arrived),assigned)
        ON CONFLICT DO NOTHING;
    IF FOUND AND opened IS NULL THEN
        UPDATE public.task t SET state='ready',ready_at=arrived
          WHERE (t.scope_id,t.task_id,t.state)=(NEW.scope_id,parent_id,'waiting')
            AND NOT EXISTS (SELECT FROM public.question q WHERE (q.scope_id,q.task_id,q.attempt_no)=
                (t.scope_id,t.task_id,t.attempt_no) AND q.closed_at IS NULL);
    END IF;
    RETURN NULL;
END $$;

-- When a late receipt invalidates a decision, the runner returns the supervisor
-- to ready in the same transaction. Never reuse the previous round's clock.
CREATE FUNCTION supervisor_ready_time() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF EXISTS (SELECT FROM public.supervisor_plan WHERE (scope_id,task_id)=(NEW.scope_id,NEW.task_id))
    THEN NEW.ready_at:=clock_timestamp(); END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION supervisor_ready_time() FROM PUBLIC;
CREATE TRIGGER supervisor_ready_time BEFORE UPDATE OF state ON task FOR EACH ROW
    WHEN (OLD.state='waiting' AND NEW.state='ready' AND OLD.ready_at=NEW.ready_at)
    EXECUTE FUNCTION supervisor_ready_time();

-- A sealed follow-up remains readable even while its first execution is queued.
-- Closing the coalescing window must not mark that work as consumed.
ALTER TABLE task_message_follow_up ADD COLUMN sealed_at timestamptz;
DROP INDEX one_pending_task_follow_up;
CREATE UNIQUE INDEX one_pending_task_follow_up ON task_message_follow_up(scope_id,recipient_task_id,recipient_attempt_no)
    WHERE consumed_at IS NULL AND sealed_at IS NULL;
ALTER TABLE task_message_delivery ADD COLUMN batched_at timestamptz;
DROP TRIGGER fixed ON task_message_delivery;
CREATE TRIGGER fixed BEFORE UPDATE ON task_message_delivery FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('read_at','follow_up_id','batched_at');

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
    SELECT least(interval '60 seconds', b.active_ms * interval '0.5 ms',
                 (v.definition::jsonb#>>'{limits,timeout_seconds}')::integer * interval '500 ms')
      INTO span FROM public.supervisor_plan p JOIN public.task t USING(scope_id,task_id)
      JOIN public.root_task r USING(scope_id,root_id,revision_no,stop_epoch)
      LEFT JOIN public.execution_budget b USING(scope_id,task_id)
      LEFT JOIN public.frozen_agent v USING(scope_id,resource_id,version)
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

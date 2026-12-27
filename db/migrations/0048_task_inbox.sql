CREATE FUNCTION inbox_task_available(sid bigint, tid bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.task t
        JOIN public.root_task r USING(scope_id,root_id)
        JOIN public.conversation c USING(scope_id,conversation_id)
        JOIN public.preset_release p USING(scope_id,resource_id,version)
        JOIN public.membership m USING(scope_id)
        WHERE (t.scope_id,t.task_id)=(sid,tid) AND m.enabled AND p.available
          AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
          AND c.trial_id IS NULL AND r.instance_id IS NOT NULL
    )
$$;
REVOKE ALL ON FUNCTION inbox_task_available(bigint,bigint) FROM PUBLIC;

CREATE TABLE task_message_subscription (
    scope_id bigint,
    source_root_id bigint,
    recipient_root_id bigint,
    source_task_id bigint NOT NULL,
    source_attempt_no integer NOT NULL,
    recipient_task_id bigint NOT NULL,
    recipient_attempt_no integer NOT NULL,
    mode text NOT NULL CHECK (mode IN ('passive','follow')),
    PRIMARY KEY (scope_id,source_root_id,recipient_root_id),
    FOREIGN KEY (scope_id,source_root_id) REFERENCES root_task ON DELETE CASCADE,
    FOREIGN KEY (scope_id,recipient_root_id) REFERENCES root_task ON DELETE CASCADE,
    FOREIGN KEY (scope_id,source_task_id,source_attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY (scope_id,recipient_task_id,recipient_attempt_no) REFERENCES attempt ON DELETE CASCADE,
    CHECK (source_root_id<>recipient_root_id)
);
CREATE INDEX task_message_subscription_source ON task_message_subscription(scope_id,source_task_id,source_attempt_no);
ALTER TABLE task_message_subscription ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON task_message_subscription USING (
    inbox_task_available(scope_id,source_task_id) AND inbox_task_available(scope_id,recipient_task_id)
);

CREATE TABLE task_message (
    scope_id bigint,
    source_task_id bigint,
    source_attempt_no integer,
    source_event_id bigint,
    kind text NOT NULL CHECK (kind IN ('publish','request','reply','result')),
    message text,
    key_hash digest256,
    input_hash digest256,
    in_reply_to bigint,
    PRIMARY KEY (scope_id,source_event_id),
    FOREIGN KEY (scope_id,source_task_id,source_attempt_no,source_event_id) REFERENCES event ON DELETE CASCADE,
    UNIQUE (scope_id,key_hash),
    UNIQUE (scope_id,in_reply_to),
    CHECK ((kind='result')=(message IS NULL)),
    CHECK (message IS NULL OR length(btrim(message)) BETWEEN 1 AND 32000),
    CHECK ((kind='reply')=(in_reply_to IS NOT NULL)),
    CHECK ((kind='result')=(key_hash IS NULL) AND (key_hash IS NULL)=(input_hash IS NULL))
);
CREATE TRIGGER fixed BEFORE UPDATE ON task_message FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE task_message ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON task_message USING (inbox_task_available(scope_id,source_task_id));

CREATE TABLE task_message_follow_up (
    scope_id bigint,
    follow_up_id bigint GENERATED ALWAYS AS IDENTITY,
    recipient_task_id bigint NOT NULL,
    recipient_attempt_no integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    consumed_at timestamptz,
    PRIMARY KEY (scope_id,follow_up_id),
    FOREIGN KEY (scope_id,recipient_task_id,recipient_attempt_no) REFERENCES attempt ON DELETE CASCADE
);
CREATE UNIQUE INDEX one_pending_task_follow_up ON task_message_follow_up(scope_id,recipient_task_id,recipient_attempt_no)
    WHERE consumed_at IS NULL;

CREATE TABLE task_message_delivery (
    scope_id bigint,
    delivery_id bigint GENERATED ALWAYS AS IDENTITY,
    source_event_id bigint NOT NULL,
    recipient_instance_id bigint NOT NULL,
    recipient_task_id bigint NOT NULL,
    recipient_attempt_no integer NOT NULL,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    read_at timestamptz,
    follow_up_id bigint,
    PRIMARY KEY (scope_id,delivery_id),
    UNIQUE (scope_id,source_event_id,recipient_instance_id),
    FOREIGN KEY (scope_id,source_event_id) REFERENCES task_message ON DELETE CASCADE,
    FOREIGN KEY (scope_id,recipient_task_id,recipient_attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY (scope_id,recipient_instance_id) REFERENCES chat_instance ON DELETE CASCADE,
    FOREIGN KEY (scope_id,follow_up_id) REFERENCES task_message_follow_up ON DELETE SET NULL (follow_up_id)
);
ALTER TABLE task_message ADD FOREIGN KEY (scope_id,in_reply_to) REFERENCES task_message_delivery ON DELETE CASCADE;
CREATE INDEX task_inbox_recipient ON task_message_delivery(scope_id,recipient_task_id,delivery_id);
CREATE TRIGGER fixed BEFORE UPDATE ON task_message_delivery FOR EACH ROW EXECUTE FUNCTION fixed_fields('read_at','follow_up_id');
ALTER TABLE task_message_delivery ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON task_message_delivery USING (
    inbox_task_available(scope_id,recipient_task_id) AND EXISTS (SELECT FROM task_message m
        WHERE (m.scope_id,m.source_event_id)=(task_message_delivery.scope_id,task_message_delivery.source_event_id))
);

CREATE FUNCTION inbox_enqueue(sid bigint, delivery bigint) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    pending public.task_message_delivery;
    batch bigint;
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

    INSERT INTO public.task_message_follow_up(scope_id,recipient_task_id,recipient_attempt_no)
        VALUES(sid,pending.recipient_task_id,pending.recipient_attempt_no)
        ON CONFLICT(scope_id,recipient_task_id,recipient_attempt_no) WHERE consumed_at IS NULL
            DO UPDATE SET recipient_task_id=excluded.recipient_task_id RETURNING follow_up_id INTO batch;
    UPDATE public.task_message_delivery SET follow_up_id=batch
        WHERE (scope_id,delivery_id)=(sid,delivery);
END $$;
REVOKE ALL ON FUNCTION inbox_enqueue(bigint,bigint) FROM PUBLIC;

CREATE FUNCTION inbox_deliver_result() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    inserted bigint;
BEGIN
    IF NOT EXISTS (SELECT FROM public.task_message_subscription s
        WHERE (s.scope_id,s.source_task_id,s.source_attempt_no)=(NEW.scope_id,NEW.task_id,NEW.attempt_no)
    ) THEN RETURN NULL; END IF;
    IF NOT public.inbox_task_available(NEW.scope_id, NEW.task_id) OR NOT EXISTS (
        SELECT FROM public.event e
        WHERE (e.scope_id,e.task_id,e.attempt_no,e.event_id,e.kind)=
              (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.event_id,'task.done')
    ) THEN RETURN NULL; END IF;

    INSERT INTO public.task_message(scope_id,source_task_id,source_attempt_no,source_event_id,kind)
        VALUES (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.event_id,'result')
        ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN RETURN NULL; END IF;

    FOR inserted IN
        INSERT INTO public.task_message_delivery(scope_id,source_event_id,recipient_instance_id,recipient_task_id,recipient_attempt_no)
        SELECT s.scope_id,NEW.event_id,r.instance_id,t.task_id,t.attempt_no
        FROM public.task_message_subscription s
        JOIN public.task t ON (t.scope_id,t.task_id,t.attempt_no)=(s.scope_id,s.recipient_task_id,s.recipient_attempt_no)
        JOIN public.root_task r ON (r.scope_id,r.root_id,r.revision_no,r.stop_epoch)=(t.scope_id,t.root_id,t.revision_no,t.stop_epoch)
        WHERE (s.scope_id,s.source_task_id,s.source_attempt_no)=(NEW.scope_id,NEW.task_id,NEW.attempt_no)
          AND public.inbox_task_available(s.scope_id,t.task_id)
        ORDER BY r.instance_id,s.recipient_root_id
        ON CONFLICT DO NOTHING RETURNING delivery_id
    LOOP
        PERFORM public.inbox_enqueue(NEW.scope_id,inserted);
    END LOOP;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION inbox_deliver_result() FROM PUBLIC;
CREATE TRIGGER inbox_deliver_result AFTER INSERT ON expert_output FOR EACH ROW
    WHEN (NEW.body IS NOT NULL AND NEW.final_request_id IS NOT NULL) EXECUTE FUNCTION inbox_deliver_result();

CREATE TABLE guide_finalization (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    step_no integer,
    request_id uuid NOT NULL,
    through_input_id bigint NOT NULL,
    PRIMARY KEY (scope_id,task_id,attempt_no,step_no),
    FOREIGN KEY (scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,request_id) REFERENCES model_call(scope_id,task_id,request_id) ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON guide_finalization FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE guide_finalization ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON guide_finalization USING (inbox_task_available(scope_id,task_id));

CREATE FUNCTION guide_results_available(sid bigint,tid bigint,attempt integer) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT public.inbox_task_available(sid,tid) AND NOT EXISTS (
        SELECT FROM public.tool_result value
        JOIN public.tool_call call USING(scope_id,task_id,call_id)
        WHERE (call.scope_id,call.task_id,call.attempt_no)=(sid,tid,attempt)
          AND NOT EXISTS (SELECT FROM public.result_scope visible
              WHERE (visible.scope_id,visible.task_id,visible.attempt_no,visible.call_id,visible.ref,visible.version)=
                    (call.scope_id,call.task_id,call.attempt_no,call.call_id,value.ref,value.version))
    )
$$;
REVOKE ALL ON FUNCTION guide_results_available(bigint,bigint,integer) FROM PUBLIC;

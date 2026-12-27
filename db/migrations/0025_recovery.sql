-- Keep predecessor links per stream. Identities can have holes from other
-- conversations and rollbacks, so subtraction cannot detect missing events.
ALTER TABLE event ADD COLUMN previous_root bigint, ADD COLUMN previous_conversation bigint,
    ADD COLUMN wait_version integer CHECK(wait_version>0),
    ADD COLUMN call_path text, ADD COLUMN call_alias text;
ALTER TABLE event DISABLE TRIGGER fixed;
WITH chain AS (
    SELECT e.scope_id,e.task_id,e.attempt_no,e.event_id,
        lag(e.event_id,1,0::bigint) OVER (PARTITION BY e.scope_id,t.root_id ORDER BY e.event_id) AS pr,
        lag(e.event_id,1,0::bigint) OVER (PARTITION BY e.scope_id,r.conversation_id ORDER BY e.event_id) AS pc
    FROM event e JOIN task t USING(scope_id,task_id) JOIN root_task r USING(scope_id,root_id)
)
UPDATE event e SET previous_root=c.pr, previous_conversation=c.pc
FROM chain c WHERE (e.scope_id,e.task_id,e.attempt_no,e.event_id)=
                   (c.scope_id,c.task_id,c.attempt_no,c.event_id);
UPDATE event e SET call_path=x.call_path,ordinal=x.ordinal,wait_version=x.wait_version,
    call_alias=concat_ws('.',x.task_id,x.attempt_no,x.step_no,x.ordinal)
FROM tool_call x WHERE (e.scope_id,e.task_id,e.attempt_no,e.call_id)=
                         (x.scope_id,x.task_id,x.attempt_no,x.call_id);
ALTER TABLE event ENABLE TRIGGER fixed;
ALTER TABLE event ALTER COLUMN previous_root SET NOT NULL,
    ALTER COLUMN previous_conversation SET NOT NULL;
CREATE INDEX task_event_order ON event(scope_id,task_id,event_id);
CREATE FUNCTION link_event() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    cid bigint;
    rid bigint;
BEGIN
    SELECT conversation_id,root_id INTO STRICT cid,rid
    FROM public.task JOIN public.root_task USING(scope_id,root_id)
    WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id;
    -- Never take a conversation row lock after the writer's task lock.
    PERFORM pg_advisory_xact_lock(cid);
    SELECT coalesce(max(last_id) FILTER (WHERE t.root_id=rid),0),coalesce(max(last_id),0)
      INTO NEW.previous_root,NEW.previous_conversation
    FROM public.root_task r JOIN public.task t USING(scope_id,root_id)
    CROSS JOIN LATERAL (
        SELECT max(e.event_id) AS last_id FROM public.event e
        WHERE (e.scope_id,e.task_id)=(t.scope_id,t.task_id)
    ) latest WHERE r.scope_id=NEW.scope_id AND r.conversation_id=cid;
    -- The identity default ran before this lock. An earlier transaction
    -- might already have committed a higher value while this one waited.
    IF NEW.event_id<=NEW.previous_conversation THEN
        NEW.event_id := nextval('public.event_event_id_seq');
    END IF;
    IF NEW.call_id IS NOT NULL THEN
        SELECT x.call_path,x.ordinal,x.wait_version,concat_ws('.',x.task_id,x.attempt_no,x.step_no,x.ordinal)
          INTO NEW.call_path,NEW.ordinal,NEW.wait_version,NEW.call_alias
        FROM public.tool_call x WHERE (x.scope_id,x.task_id,x.attempt_no,x.call_id)=
            (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.call_id);
    ELSIF NEW.kind IN ('expert.delta','expert.reasoning') THEN
        SELECT step_no,call_path INTO NEW.step_no,NEW.call_path FROM public.model_call
          WHERE (scope_id,task_id,attempt_no,lease_epoch)=
            (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.lease_epoch)
          ORDER BY request_no DESC LIMIT 1;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION link_event() FROM PUBLIC;
CREATE TRIGGER link_event BEFORE INSERT ON event FOR EACH ROW EXECUTE FUNCTION link_event();

DROP INDEX lease_events;
CREATE UNIQUE INDEX lease_events ON event(scope_id,task_id,attempt_no,kind,lease_epoch)
    WHERE lease_epoch IS NOT NULL AND kind NOT IN
    ('step.completed','expert.delta','expert.reasoning','context.compacting','context.compacted',
     'expert.intermediate','tool.started','tool.delta','tool.finished');
DROP INDEX tool_events;
CREATE UNIQUE INDEX tool_events ON event(scope_id,task_id,call_id,kind)
    WHERE call_id IS NOT NULL AND kind<>'tool.delta';

-- The HTTP role can read only the original, non-sensitive verification handles.
CREATE VIEW pending_writes WITH (security_barrier=true) AS
    SELECT scope_id,conversation_id,root_id,operation_id,observation,tracking,queryable,
           query_ref,marked_at,observed_at
    FROM operation JOIN task USING(scope_id,task_id) JOIN root_task USING(scope_id,root_id)
    JOIN membership USING(scope_id)
    WHERE scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND enabled
      AND observation IN ('sending','accepted','unknown');

-- Published objects are immutable and scoped to one task. When the references
-- cascade away, let the existing mark-and-sweep service collect immediately.
CREATE FUNCTION release_upload() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    k text;
BEGIN
    IF TG_TABLE_NAME='stored_object' THEN k:=OLD.object_key;
    ELSE k:=OLD.manifest_key; END IF;
    UPDATE public.checkpoint_upload SET expires_at=statement_timestamp()
    WHERE scope_id=OLD.scope_id AND object_key=k;
    RETURN OLD;
END $$;
REVOKE ALL ON FUNCTION release_upload() FROM PUBLIC;
CREATE TRIGGER release_blob AFTER DELETE ON stored_object FOR EACH ROW EXECUTE FUNCTION release_upload();
CREATE TRIGGER release_manifest AFTER DELETE ON checkpoint FOR EACH ROW EXECUTE FUNCTION release_upload();

CREATE TABLE question (
    scope_id bigint NOT NULL,
    root_id bigint NOT NULL,
    revision_no integer NOT NULL,
    task_id bigint NOT NULL,
    attempt_no integer NOT NULL,
    question_id bigint GENERATED ALWAYS AS IDENTITY,
    wait_version integer NOT NULL CHECK(wait_version>0),
    recipient_id bigint NOT NULL,
    text text NOT NULL CHECK(length(btrim(text))>0 AND length(text)<=32000),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    closed_at timestamptz,
    answer text CHECK(answer IS NULL OR
        (length(btrim(answer))>0 AND length(answer)<=32000 AND closed_at IS NOT NULL)),
    PRIMARY KEY(scope_id,root_id,revision_no,task_id,attempt_no,question_id),
    FOREIGN KEY(scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE,
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);
CREATE INDEX pending_recipient ON question(scope_id,recipient_id,created_at,question_id)
    WHERE closed_at IS NULL;
ALTER TABLE question ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_question ON question USING
    ((scope_id,recipient_id) IN (SELECT scope_id,principal_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON question FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('answer','closed_at');
CREATE TRIGGER closed BEFORE UPDATE ON question FOR EACH ROW WHEN (OLD.closed_at IS NOT NULL)
    EXECUTE FUNCTION fixed_fields();

CREATE FUNCTION question_event() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    kind text;
BEGIN
    IF TG_OP='INSERT' THEN
        PERFORM 1 FROM public.task t JOIN public.root_task r USING(scope_id,root_id,revision_no,stop_epoch)
        JOIN public.membership m USING(scope_id)
        WHERE (scope_id,root_id,revision_no,task_id,attempt_no,m.principal_id)=
            (NEW.scope_id,NEW.root_id,NEW.revision_no,NEW.task_id,NEW.attempt_no,NEW.recipient_id)
            AND m.enabled AND r.state IN ('active','waiting') AND t.state='waiting' FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'inactive question' USING ERRCODE='23514'; END IF;
        kind:='question.waiting';
    ELSIF NEW.answer IS NOT NULL THEN
        kind:='question.resumed';
    ELSE RETURN NEW;
    END IF;
    INSERT INTO public.event(scope_id,task_id,attempt_no,kind,wait_version)
    VALUES(NEW.scope_id,NEW.task_id,NEW.attempt_no,kind,NEW.wait_version);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION question_event() FROM PUBLIC;
CREATE TRIGGER question_event AFTER INSERT OR UPDATE ON question FOR EACH ROW EXECUTE FUNCTION question_event();

CREATE FUNCTION close_questions() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF TG_TABLE_NAME='membership' THEN
        UPDATE public.question SET closed_at=clock_timestamp()
        WHERE scope_id=OLD.scope_id AND closed_at IS NULL;
    ELSE
        UPDATE public.question SET closed_at=clock_timestamp()
        WHERE scope_id=OLD.scope_id AND root_id=OLD.root_id AND closed_at IS NULL;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION close_questions() FROM PUBLIC;
CREATE TRIGGER revoked AFTER UPDATE OF enabled ON membership FOR EACH ROW WHEN (NOT NEW.enabled)
    EXECUTE FUNCTION close_questions();
CREATE TRIGGER invalidate_questions AFTER UPDATE ON root_task FOR EACH ROW
    WHEN (OLD.revision_no<>NEW.revision_no OR NEW.state NOT IN ('active','waiting'))
    EXECUTE FUNCTION close_questions();

-- Replace the consumed dispatch only once when the original attempt resumes.
-- A fresh lease epoch is still required before any worker can execute.
CREATE FUNCTION redispatch_answer() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF EXISTS (SELECT FROM public.question q WHERE q.scope_id=NEW.scope_id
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
REVOKE ALL ON FUNCTION redispatch_answer() FROM PUBLIC;
CREATE TRIGGER redispatch_answer AFTER UPDATE ON task FOR EACH ROW
    WHEN (OLD.state='waiting' AND NEW.state='ready') EXECUTE FUNCTION redispatch_answer();

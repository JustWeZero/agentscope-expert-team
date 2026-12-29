ALTER TABLE external_job
    ADD COLUMN cancel_at timestamptz,
    ADD COLUMN late_state text CHECK (late_state IN ('succeeded','failed','remote_cancelled')),
    ADD COLUMN late_at timestamptz,
    ADD COLUMN late_receipt bytea,
    ADD CHECK ((late_state IS NULL AND late_at IS NULL AND late_receipt IS NULL)
        OR (late_state IS NOT NULL AND late_at IS NOT NULL AND late_receipt IS NOT NULL)),
    ADD CHECK (cancel_state IS NULL OR cancel_state IN ('sending','unconfirmed','requested','confirmed')),
    ADD CHECK (coalesce(cancel_state IN ('requested','confirmed'),false) = (cancel_receipt IS NOT NULL AND cancel_at IS NOT NULL));


DROP TRIGGER fixed ON external_job;
CREATE TRIGGER fixed BEFORE UPDATE ON external_job FOR EACH ROW EXECUTE FUNCTION fixed_fields(
    'state','receipt','receipt_id','remote_id','observation','result_version','read_at','error',
    'accepted_at','observed_at','completed_at','deadline_at','next_poll_at','poll_token','poll_until',
    'result_expires_at','prefetch_after','poll_count','failures','callback_seq','hint_remote_id','hint_seq',
    'cancel_state','cancel_receipt','cancel_at','late_state','late_at','late_receipt','delivered_at');

CREATE FUNCTION job_cancel_allowed(jid uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.external_job j
        JOIN public.root_task r USING(scope_id,root_id,revision_no)
        JOIN public.task t USING(scope_id,task_id,root_id,revision_no,attempt_no)
        JOIN public.mcp_publication p ON (p.connection_id,p.version)=(j.connection_id,j.connection_version)
        JOIN public.operation o ON (o.scope_id,o.task_id,o.operation_id)=(j.scope_id,j.task_id,j.operation_id)
        WHERE j.job_id=jid AND j.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND j.state IN ('accepted','running') AND j.deadline_at>clock_timestamp()
          AND j.cancel_state IS NULL AND o.tracking='active' AND r.state<>'cancelled'
          AND public.job_result_allowed(jid)
          AND EXISTS (
              SELECT FROM jsonb_array_elements(p.draft->'capabilities') AS c
              WHERE c->>'tool'=j.ref->>'tool' AND c->>'stop' IS NOT NULL
          )
    )
$$;

CREATE FUNCTION mark_job_cancel(jid uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE public.external_job SET cancel_state='sending'
    WHERE job_id=jid AND scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND cancel_state IS NULL AND state IN ('accepted','running')
      AND deadline_at>clock_timestamp() AND public.job_cancel_allowed(jid);
    RETURN FOUND;
END $$;

CREATE FUNCTION stop_job_tracking(jid uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE oid bigint;
BEGIN
    UPDATE public.external_job j SET state='stopped',next_poll_at=NULL,error='tracking_stopped'
    WHERE job_id=jid AND scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND j.state IN ('prepared','sending','unknown','accepted','running')
      AND public.trial_task_visible(j.scope_id,j.task_id)
      AND EXISTS (SELECT FROM public.root_task r WHERE
             (r.scope_id,r.root_id,r.revision_no)=(j.scope_id,j.root_id,j.revision_no))
    RETURNING j.operation_id INTO oid;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.operation SET tracking='stopped' WHERE operation_id=oid;
    RETURN true;
END $$;

CREATE FUNCTION record_late_job(jid uuid, remote_state text, oid text, rid jsonb, sealed bytea) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE op bigint;
BEGIN
    UPDATE public.external_job j SET late_state=remote_state,late_at=clock_timestamp(),late_receipt=sealed
    WHERE j.job_id=jid AND j.operation_id::text=oid AND j.remote_id=rid
      AND j.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND public.trial_task_visible(j.scope_id,j.task_id)
      AND j.state IN ('stopped','timed_out') AND j.late_state IS NULL
    RETURNING j.operation_id INTO op;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.operation SET observation=remote_state,receipt_ref=gen_random_uuid()
    WHERE operation_id=op AND observation IN ('accepted','sending','unknown');
    RETURN true;
END $$;

CREATE FUNCTION stop_closed_jobs() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    WITH closed AS (
        UPDATE public.external_job j SET state='stopped',next_poll_at=NULL,error='tracking_stopped'
        WHERE (j.scope_id,j.root_id)=(OLD.scope_id,OLD.root_id)
          AND j.state IN ('prepared','sending','unknown','accepted','running')
          AND (TG_TABLE_NAME='root_task' OR j.task_id=(to_jsonb(OLD)->>'task_id')::bigint)
          AND j.revision_no=OLD.revision_no
        RETURNING j.operation_id
    )
    UPDATE public.operation SET tracking='stopped'
    WHERE operation_id IN (SELECT operation_id FROM closed);
    RETURN NULL;
END $$;

CREATE TRIGGER stop_closed_jobs AFTER UPDATE ON root_task FOR EACH ROW
WHEN (OLD.revision_no IS DISTINCT FROM NEW.revision_no OR
      OLD.stop_epoch IS DISTINCT FROM NEW.stop_epoch OR
      (OLD.state IS DISTINCT FROM NEW.state AND NEW.state IN ('done','partial','failed','cancelled')))
EXECUTE FUNCTION stop_closed_jobs();

CREATE TRIGGER stop_closed_jobs AFTER UPDATE ON task FOR EACH ROW
WHEN (OLD.attempt_no IS DISTINCT FROM NEW.attempt_no OR OLD.revision_no IS DISTINCT FROM NEW.revision_no OR
      (OLD.state IS DISTINCT FROM NEW.state AND NEW.state IN ('done','failed','cancelled')))
EXECUTE FUNCTION stop_closed_jobs();

REVOKE ALL ON FUNCTION job_cancel_allowed(uuid),mark_job_cancel(uuid),stop_job_tracking(uuid),
    record_late_job(uuid,text,text,jsonb,bytea),stop_closed_jobs() FROM PUBLIC;


CREATE TABLE mcp_job_receipt (
    scope_id bigint NOT NULL,
    task_id bigint NOT NULL,
    operation_id bigint PRIMARY KEY REFERENCES mcp_trace(operation_id) ON DELETE CASCADE,
    attempt_no integer NOT NULL,
    receipt_id uuid NOT NULL UNIQUE,
    job_id uuid NOT NULL UNIQUE,
    sealed bytea NOT NULL,
    saved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY(scope_id,task_id,receipt_id) REFERENCES mcp_invocation(scope_id,task_id,request_id) ON DELETE CASCADE,
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_job_receipt FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE mcp_job_receipt ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON mcp_job_receipt USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
    AND (trial_dispatch_role() OR trial_task_visible(scope_id,task_id))
    AND scope_id IN (SELECT scope_id FROM membership WHERE enabled)
);

CREATE FUNCTION mcp_job_adoption_allowed(rid uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.mcp_job_receipt s
        JOIN public.mcp_trace h USING(scope_id,task_id,operation_id)
        JOIN public.operation o USING(scope_id,task_id,operation_id,attempt_no)
        JOIN public.intent i USING(scope_id,task_id,operation_id)
        JOIN public.task t USING(scope_id,task_id,root_id,revision_no,resource_id,version,attempt_no)
        JOIN public.root_task r USING(scope_id,root_id,revision_no)
        JOIN public.mcp_release x USING(scope_id,resource_id,version)
        JOIN public.task_tool_policy q USING(scope_id,task_id,root_id,revision_no,resource_id,version,attempt_no)
        WHERE s.receipt_id=rid AND s.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND public.trial_task_visible(t.scope_id,t.task_id) AND i.revoked_at IS NULL
          AND o.observation IN ('accepted','sending','unknown','succeeded','failed','remote_cancelled')
          AND (o.tracking='active' OR EXISTS (SELECT FROM public.external_job j WHERE j.job_id=s.job_id))
          AND r.state<>'cancelled' AND t.state<>'cancelled' AND x.available
          AND q.admitted AND NOT q.read_only AND (q.allowed_tools IS NULL OR h.ref->>'tool'=ANY(q.allowed_tools))
          AND public.lock_mcp_publication((h.ref->>'id')::bigint,(h.ref->>'version')::integer)
    )
$$;

CREATE FUNCTION job_repair_ready(jid uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.external_job j
        WHERE j.job_id=jid AND j.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND public.trial_task_visible(j.scope_id,j.task_id) AND public.job_result_allowed(jid)
          AND NOT EXISTS (
              SELECT FROM public.external_job s
              WHERE (s.scope_id,s.task_id,s.attempt_no,s.reply_id)=(j.scope_id,j.task_id,j.attempt_no,j.reply_id)
                AND s.job_id<>j.job_id
                AND coalesce(s.late_state,s.state) NOT IN ('succeeded','failed','remote_cancelled')
          )
          AND NOT EXISTS (
              SELECT FROM public.tool_call own JOIN public.tool_call s USING(scope_id,task_id,attempt_no,request_id)
              WHERE (own.scope_id,own.task_id,own.attempt_no,own.call_id)=(j.scope_id,j.task_id,j.attempt_no,j.call_id)
                AND own.reply_id=j.reply_id AND s.call_id<>own.call_id AND s.result_hash IS NULL
                AND NOT EXISTS (
                    SELECT FROM public.external_job sibling
                    WHERE (sibling.scope_id,sibling.task_id,sibling.attempt_no,sibling.reply_id,sibling.call_id)
                        =(s.scope_id,s.task_id,s.attempt_no,s.reply_id,s.call_id)
                      AND coalesce(sibling.late_state,sibling.state) IN ('succeeded','failed','remote_cancelled')
                )
          )
    )
$$;

CREATE FUNCTION repair_job_operation(jid uuid, observed text, proof uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE public.operation o SET observation=observed,receipt_ref=proof
    FROM public.external_job j
    WHERE j.job_id=jid AND (j.scope_id,j.task_id,j.operation_id)=(o.scope_id,o.task_id,o.operation_id)
      AND observed IN ('succeeded','failed','remote_cancelled') AND proof IS NOT NULL
      AND (j.state=observed OR j.late_state=observed)
      AND o.observation IN ('sending','accepted','unknown') AND public.job_repair_ready(jid);
    RETURN FOUND;
END $$;

REVOKE ALL ON FUNCTION mcp_job_adoption_allowed(uuid),job_repair_ready(uuid),
    repair_job_operation(uuid,text,uuid) FROM PUBLIC;


CREATE FUNCTION repair_job_acceptance(jid uuid, sealed bytea, rid jsonb, deadline_seconds integer, delay_seconds integer)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE oid bigint;
BEGIN
    UPDATE public.external_job j SET state=CASE WHEN j.state='stopped' THEN j.state ELSE 'accepted' END,
        receipt=sealed,receipt_id=gen_random_uuid(),remote_id=rid,
        accepted_at=clock_timestamp(),deadline_at=j.created_at+make_interval(secs=>deadline_seconds),
        next_poll_at=CASE WHEN j.state<>'stopped' THEN clock_timestamp()+make_interval(secs=>delay_seconds) END
    WHERE job_id=jid AND state IN ('sending','unknown','stopped') AND receipt_id IS NULL AND late_state IS NULL
      AND EXISTS (SELECT FROM public.operation o WHERE o.operation_id=j.operation_id
                  AND o.observation IN ('sending','unknown'))
      AND public.job_repair_ready(jid)
    RETURNING operation_id INTO oid;
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.operation SET observation='accepted' WHERE operation_id=oid AND observation IN ('sending','unknown');
    RETURN true;
END $$;

CREATE FUNCTION repair_job_unconfirmed(jid uuid, sealed bytea, rid jsonb, verified text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE public.external_job j SET state='stopped',
         late_state=verified,late_at=clock_timestamp(),late_receipt=sealed,remote_id=rid,
         error='tracking_stopped',next_poll_at=NULL
    WHERE job_id=jid AND state IN ('sending','unknown','stopped') AND remote_id IS NULL
      AND EXISTS (SELECT FROM public.operation o WHERE o.operation_id=j.operation_id
                  AND o.observation IN ('sending','unknown'))
      AND late_state IS NULL AND public.job_repair_ready(jid);
    RETURN FOUND;
END $$;

REVOKE ALL ON FUNCTION repair_job_acceptance(uuid,bytea,jsonb,integer,integer),
    repair_job_unconfirmed(uuid,bytea,jsonb,text) FROM PUBLIC;

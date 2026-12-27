-- The request row is both the durable dispatch intent and its one-shot receipt.
-- Only this migration interprets the numbering convention of 0007..0012.
DROP TRIGGER fixed ON model_call;
ALTER TABLE model_call
    DROP CONSTRAINT model_call_pkey,
    DROP CONSTRAINT model_call_request_id_key,
    ADD PRIMARY KEY (request_id),
    ADD COLUMN revision_no integer,
    ADD COLUMN call_path text NOT NULL DEFAULT 'root' CHECK (call_path ~ '^[a-zA-Z0-9_-]{1,64}$'),
    ADD COLUMN request_no integer CHECK (request_no > 0),
    ADD COLUMN purpose text CHECK (purpose IN ('initial','continuation','summary')),
    ADD COLUMN input_hash digest256,
    ADD COLUMN response_hash digest256,
    ADD COLUMN retry_of uuid,
    ADD COLUMN retry_safe boolean NOT NULL DEFAULT false;

UPDATE model_call m SET revision_no=t.revision_no, request_no=m.step_no,
    purpose=CASE WHEN m.step_no=1 THEN 'initial' ELSE 'summary' END
FROM task t WHERE (t.scope_id,t.task_id)=(m.scope_id,m.task_id);

ALTER TABLE model_call
    ALTER COLUMN revision_no SET NOT NULL,
    ALTER COLUMN request_no SET NOT NULL,
    ALTER COLUMN purpose SET NOT NULL,
    ADD UNIQUE (scope_id,task_id,request_id),
    ADD UNIQUE (scope_id,task_id,revision_no,call_path,request_no),
    ADD UNIQUE (retry_of),
    ADD FOREIGN KEY (scope_id,task_id,retry_of)
        REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED,
    ADD CHECK (response_hash IS NULL OR outcome='completed'),
    ADD CHECK (NOT retry_safe OR (outcome='credential_unavailable' AND provider_request_id IS NULL
        AND generation_id IS NULL AND input_tokens IS NULL));
CREATE UNIQUE INDEX model_step ON model_call(scope_id,task_id,revision_no,call_path,step_no)
    WHERE retry_of IS NULL;
CREATE TRIGGER fixed BEFORE UPDATE ON model_call FOR EACH ROW
    WHEN (OLD.finished_at IS NOT NULL OR NEW.finished_at IS NULL) EXECUTE FUNCTION fixed_fields();
CREATE TRIGGER fixed_intent BEFORE UPDATE ON model_call FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('outcome','finished_at','provider_request_id','generation_id',
        'first_ms','provider_ms','input_tokens','output_tokens','response_hash','retry_safe');

CREATE FUNCTION guard_model_completion() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    job public.task;
BEGIN
    job := public.lock_execution(NEW.scope_id,NEW.task_id);
    IF (job.attempt_no,job.lease_epoch,job.revision_no) IS DISTINCT FROM
       (NEW.attempt_no,NEW.lease_epoch,NEW.revision_no) OR NEW.input_hash IS NULL THEN
        RAISE EXCEPTION 'stale completion' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_model_completion() FROM PUBLIC;
CREATE TRIGGER guard_completion BEFORE UPDATE ON model_call FOR EACH ROW
    WHEN (NEW.outcome='completed') EXECUTE FUNCTION guard_model_completion();

-- The old ledger did not keep an effective prompt digest or a response digest.
-- Preserve that absence. Only an already published result can acquire a legacy link.
DROP TRIGGER fixed ON checkpoint;
DROP TRIGGER fixed ON expert_output;
ALTER TABLE checkpoint ADD COLUMN request_id uuid, ADD COLUMN response_hash digest256,
    ADD COLUMN reply_id nonempty,
    ADD FOREIGN KEY (scope_id,task_id,request_id)
        REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE expert_output ADD COLUMN final_request_id uuid,
    ADD FOREIGN KEY (scope_id,task_id,final_request_id)
        REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED;
CREATE UNIQUE INDEX one_final_request ON expert_output(scope_id,task_id) WHERE final_request_id IS NOT NULL;
UPDATE checkpoint c SET request_id=m.request_id FROM model_call m
    WHERE (c.scope_id,c.task_id,c.attempt_no,c.lease_epoch,c.call_path,c.step_no)=
          (m.scope_id,m.task_id,m.attempt_no,m.lease_epoch,m.call_path,m.step_no)
      AND m.outcome='completed' AND m.purpose='initial';
UPDATE expert_output o SET final_request_id=c.request_id
    FROM event e JOIN task t USING(scope_id,task_id,attempt_no,lease_epoch)
    JOIN root_task r USING(scope_id,root_id,revision_no)
    JOIN checkpoint c USING(scope_id,task_id,attempt_no,lease_epoch)
    WHERE (o.scope_id,o.task_id,o.attempt_no,o.event_id)=(e.scope_id,e.task_id,e.attempt_no,e.event_id)
      AND e.kind='task.done' AND t.state='done' AND r.state='done'
      AND c.request_id IS NOT NULL AND o.body IS NOT NULL;
CREATE TRIGGER fixed BEFORE UPDATE ON checkpoint FOR EACH ROW EXECUTE FUNCTION fixed_fields();
CREATE OR REPLACE VIEW current_checkpoint WITH (security_invoker=true) AS
    SELECT DISTINCT ON (scope_id,task_id,attempt_no,call_path) *
    FROM checkpoint ORDER BY scope_id,task_id,attempt_no,call_path,step_no DESC;
CREATE TRIGGER fixed BEFORE UPDATE ON expert_output FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE context_summary ADD COLUMN request_id uuid REFERENCES model_call(request_id)
    DEFERRABLE INITIALLY DEFERRED;

-- A compression event names a particular request, independent of the writer's lease.
ALTER TABLE event ADD COLUMN request_id uuid,
    ADD FOREIGN KEY (scope_id,task_id,request_id)
        REFERENCES model_call(scope_id,task_id,request_id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE event ADD CONSTRAINT compression_request
    CHECK ((kind IN ('context.compacting','context.compacted')) = (request_id IS NOT NULL)) NOT VALID;
DROP INDEX lease_events;
CREATE UNIQUE INDEX lease_events ON event(scope_id,task_id,attempt_no,kind,lease_epoch)
    WHERE lease_epoch IS NOT NULL AND kind NOT IN
    ('step.completed','expert.delta','expert.reasoning','context.compacting','context.compacted');
CREATE UNIQUE INDEX compression_events ON event(request_id,kind) WHERE request_id IS NOT NULL;
CREATE UNIQUE INDEX terminal_event ON event(scope_id,task_id)
    WHERE kind IN ('task.done','task.failed','task.cancelled');

CREATE OR REPLACE FUNCTION guard_model_dispatch() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    grant_row record;
    job public.task;
    prior public.model_call;
BEGIN
    SELECT * INTO job FROM public.task WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id FOR UPDATE;
    SELECT b.binding_ref,b.mode,
           b.revoked_at IS NULL AND m.revoked_at IS NULL AND e.revoked_at IS NULL
           AND e.binding_ref=b.binding_ref AND a.kind='agent' AND c.kind='model' AS allowed
    INTO grant_row
    FROM public.model_binding b
    JOIN public.resource_version e USING(scope_id,resource_id,version)
    JOIN public.resource a USING(scope_id,resource_id)
    JOIN public.resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN public.resource c ON (c.scope_id,c.resource_id)=(m.scope_id,m.resource_id)
    WHERE (b.scope_id,b.resource_id,b.version)=(job.scope_id,job.resource_id,job.version)
    FOR SHARE OF b,m,e;
    IF FOUND AND NOT grant_row.allowed THEN
        RAISE EXCEPTION 'model authorization revoked' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='model_call' THEN
        IF grant_row.binding_ref IS DISTINCT FROM NEW.binding_ref OR grant_row.mode IS DISTINCT FROM NEW.mode
           OR (job.revision_no,job.attempt_no,job.lease_epoch,job.state) IS DISTINCT FROM
              (NEW.revision_no,NEW.attempt_no,NEW.lease_epoch,'running'::text)
           OR job.due<=clock_timestamp() OR NEW.outcome<>'sending'
           OR NOT EXISTS (SELECT FROM public.event WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
               AND attempt_no=NEW.attempt_no AND lease_epoch=NEW.lease_epoch AND kind='task.started') THEN
            RAISE EXCEPTION 'invalid dispatch' USING ERRCODE='23514';
        END IF;
        IF EXISTS (SELECT FROM public.checkpoint WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
            AND call_path=NEW.call_path AND step_no>=NEW.step_no) THEN
            RAISE EXCEPTION 'step already saved' USING ERRCODE='23514',CONSTRAINT='model_step_closed';
        END IF;
        IF EXISTS (SELECT FROM public.model_call WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
                   AND input_hash IS NULL) THEN
            RAISE EXCEPTION 'unverified legacy intent' USING ERRCODE='23514';
        END IF;
        IF NOT EXISTS (SELECT FROM public.step WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
            AND attempt_no=NEW.attempt_no AND call_path=NEW.call_path AND step_no=NEW.step_no
            AND input_hash=NEW.input_hash) THEN
            RAISE EXCEPTION 'missing or changed step input' USING ERRCODE='23514';
        END IF;
        IF NEW.retry_of IS NOT NULL THEN
            SELECT * INTO prior FROM public.model_call WHERE request_id=NEW.retry_of;
            IF NOT FOUND OR NOT prior.retry_safe OR NEW.request_no<=prior.request_no OR
                (prior.scope_id,prior.task_id,prior.revision_no,prior.call_path,prior.step_no,
                 prior.purpose,prior.input_hash,prior.binding_ref) IS DISTINCT FROM
                (NEW.scope_id,NEW.task_id,NEW.revision_no,NEW.call_path,NEW.step_no,
                 NEW.purpose,NEW.input_hash,NEW.binding_ref) THEN
                RAISE EXCEPTION 'unsafe retry' USING ERRCODE='23514';
            END IF;
        END IF;
    ELSIF TG_TABLE_NAME='checkpoint' THEN
        IF NEW.request_id IS NULL THEN
            IF EXISTS (SELECT FROM public.model_call WHERE scope_id=NEW.scope_id AND task_id=NEW.task_id
                    AND call_path=NEW.call_path AND step_no=NEW.step_no) THEN
                RAISE EXCEPTION 'missing model reference' USING ERRCODE='23514';
            END IF;
        ELSIF NOT EXISTS (
            SELECT FROM public.model_call m
            JOIN public.step s USING(scope_id,task_id,attempt_no,call_path,step_no,input_hash)
            WHERE (m.scope_id,m.task_id,m.attempt_no,m.call_path,m.step_no,m.lease_epoch)=
                  (NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.call_path,NEW.step_no,NEW.lease_epoch)
              AND m.request_id=NEW.request_id AND m.outcome='completed'
              AND (m.purpose='summary')=(NEW.reply_id IS NULL)
              AND m.response_hash=NEW.response_hash) THEN
            RAISE EXCEPTION 'unverified model result' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;

-- Emit in the same transaction as the reservation or the verified checkpoint.
CREATE FUNCTION record_compression() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    INSERT INTO public.event(scope_id,task_id,attempt_no,lease_epoch,kind,request_id)
    VALUES(NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.lease_epoch,TG_ARGV[0],NEW.request_id);
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION record_compression() FROM PUBLIC;
CREATE TRIGGER compacting AFTER INSERT ON model_call FOR EACH ROW
    WHEN (NEW.purpose='summary') EXECUTE FUNCTION record_compression('context.compacting');
CREATE TRIGGER compacted AFTER INSERT ON checkpoint FOR EACH ROW
    WHEN (NEW.request_id IS NOT NULL AND NEW.reply_id IS NULL)
    EXECUTE FUNCTION record_compression('context.compacted');

-- Enforce the same relationships for direct SQL writers and the trusted driver.
CREATE FUNCTION guard_result() RETURNS trigger LANGUAGE plpgsql
    SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    terminal public.event;
BEGIN
    IF TG_TABLE_NAME='expert_output' THEN
        SELECT * INTO STRICT terminal FROM public.event
        WHERE (scope_id,task_id,attempt_no,event_id)=(NEW.scope_id,NEW.task_id,NEW.attempt_no,NEW.event_id);
        IF terminal.kind<>'task.done' THEN
            IF NEW.final_request_id IS NOT NULL THEN
                RAISE EXCEPTION 'unexpected answer reference' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END IF;
        IF NOT EXISTS (
            SELECT FROM public.current_checkpoint c
            JOIN public.model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,request_id,response_hash)
            JOIN public.task t USING(scope_id,task_id,attempt_no)
            WHERE (c.scope_id,c.task_id,c.attempt_no,c.call_path)=(NEW.scope_id,NEW.task_id,NEW.attempt_no,'root')
              AND t.state='running' AND t.due>clock_timestamp() AND t.lease_epoch=terminal.lease_epoch
              AND c.reply_id IS NOT NULL AND m.request_id=NEW.final_request_id
              AND m.outcome='completed' AND m.purpose<>'summary'
              AND m.response_hash=sha256(convert_to(NEW.body,'UTF8'))) THEN
            RAISE EXCEPTION 'invalid final request' USING ERRCODE='23514';
        END IF;
    ELSIF NOT EXISTS (
        SELECT FROM public.model_call m
        JOIN public.checkpoint c USING(scope_id,task_id,attempt_no,call_path,step_no,request_id,response_hash)
        JOIN public.task t USING(scope_id,task_id,attempt_no,revision_no)
        JOIN public.root_task r USING(scope_id,root_id,revision_no)
        JOIN public.root_task h ON (h.scope_id,h.conversation_id,h.root_id)=
            (r.scope_id,r.conversation_id,NEW.through_root)
        WHERE m.scope_id=NEW.scope_id AND t.root_id=NEW.root_id AND m.call_path='root'
          AND m.request_id=NEW.request_id AND m.purpose='summary' AND m.outcome='completed'
          AND m.response_hash=sha256(convert_to(NEW.body,'UTF8')) AND h.state='done'
          AND t.state='running' AND t.due>clock_timestamp()) THEN
        RAISE EXCEPTION 'invalid summary request' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_result() FROM PUBLIC;
CREATE TRIGGER guard_result BEFORE INSERT ON expert_output FOR EACH ROW EXECUTE FUNCTION guard_result();
CREATE TRIGGER guard_result BEFORE INSERT ON context_summary FOR EACH ROW EXECUTE FUNCTION guard_result();

-- One row per task. The attempt and epoch describe the current task, not a filter
-- on its historical charges. A missing report must not turn into a measured zero.
CREATE OR REPLACE VIEW turn_stats WITH (security_barrier=true) AS
    SELECT t.scope_id,t.task_id,t.attempt_no,t.lease_epoch,
           round(sum(greatest(0,extract(epoch FROM c.finished_at-c.started_at)*1000))
               FILTER (WHERE c.finished_at IS NOT NULL))::bigint AS elapsed_ms,
           CASE WHEN bool_and(c.input_tokens IS NOT NULL) THEN sum(c.input_tokens)::bigint END AS input_tokens,
           CASE WHEN bool_and(c.output_tokens IS NOT NULL) THEN sum(c.output_tokens)::bigint END AS output_tokens
    FROM task t JOIN model_call c USING(scope_id,task_id)
    JOIN membership u USING(scope_id)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND u.enabled AND NOT c.retry_safe
    GROUP BY t.scope_id,t.task_id,t.attempt_no,t.lease_epoch;

CREATE OR REPLACE VIEW context_calls WITH (security_barrier=true) AS
    SELECT r.scope_id,r.conversation_id,r.root_id,c.step_no,
           c.input_tokens+c.output_tokens AS tokens,
           (r.state='done' AND r.revision_no=t.revision_no AND c.request_id=o.final_request_id) AS answer,
           (c.outcome='sending' AND c.purpose='summary' AND t.state='running'
                AND c.lease_epoch=t.lease_epoch AND c.attempt_no=t.attempt_no AND t.due>clock_timestamp()) AS compressing,
           (summary.root_id IS NOT NULL) AS compressed,
           (c.input_tokens IS NULL AND NOT c.retry_safe AND
             (c.outcome<>'sending' OR t.state<>'running' OR c.lease_epoch<>t.lease_epoch
              OR c.attempt_no<>t.attempt_no OR t.due<=clock_timestamp())) AS missing,
           c.request_id,c.purpose,c.retry_of
    FROM model_call c
    JOIN membership u USING(scope_id)
    JOIN task t USING(scope_id,task_id)
    JOIN root_task r USING(scope_id,root_id)
    LEFT JOIN context_summary summary USING(scope_id,root_id)
    LEFT JOIN expert_output o ON (o.scope_id,o.task_id)=(c.scope_id,c.task_id) AND o.final_request_id IS NOT NULL
    WHERE c.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND u.enabled;

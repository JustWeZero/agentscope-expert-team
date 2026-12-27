CREATE TABLE team_budget (
    scope_id bigint,
    root_id bigint,
    parallel integer NOT NULL CHECK (parallel BETWEEN 1 AND 32),
    depth integer NOT NULL CHECK (depth BETWEEN 1 AND 32),
    per_expert integer NOT NULL CHECK (per_expert BETWEEN 1 AND 1000),
    retries integer NOT NULL CHECK (retries BETWEEN 0 AND 3),
    queue_seconds integer NOT NULL CHECK (queue_seconds BETWEEN 1 AND 86400),
    attempt_seconds integer NOT NULL CHECK (attempt_seconds BETWEEN 1 AND 86400),
    active_seconds integer NOT NULL CHECK (active_seconds BETWEEN 1 AND 86400),
    PRIMARY KEY (scope_id,root_id),
    FOREIGN KEY (scope_id,root_id) REFERENCES root_task ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON team_budget FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE team_budget ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON team_budget USING (EXISTS (
    SELECT FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
    WHERE (r.scope_id,r.root_id)=(team_budget.scope_id,team_budget.root_id) AND c.trial_id IS NULL
));

CREATE TABLE team_interval (
    scope_id bigint,
    root_id bigint NOT NULL,
    task_id bigint NOT NULL,
    attempt_no integer NOT NULL,
    interval_id bigint GENERATED ALWAYS AS IDENTITY,
    phase text NOT NULL CHECK (phase IN ('queue','active','user','external','dependency')),
    began_at timestamptz NOT NULL,
    ended_at timestamptz CHECK (ended_at>=began_at),
    PRIMARY KEY (scope_id,interval_id),
    FOREIGN KEY (scope_id,root_id) REFERENCES team_budget ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED
);
CREATE UNIQUE INDEX team_open_interval ON team_interval(scope_id,task_id) WHERE ended_at IS NULL;
CREATE INDEX team_root_intervals ON team_interval(scope_id,root_id,task_id,attempt_no);

CREATE TABLE team_decision_budget (
    scope_id bigint,
    root_id bigint,
    revision_no integer,
    decision_no integer CHECK (decision_no>0),
    meaningful boolean NOT NULL,
    PRIMARY KEY (scope_id,root_id,revision_no,decision_no),
    FOREIGN KEY (scope_id,root_id) REFERENCES team_budget ON DELETE CASCADE,
    FOREIGN KEY (scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE
);
ALTER TABLE team_decision_budget ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON team_decision_budget USING (EXISTS (SELECT FROM team_budget b
    WHERE (b.scope_id,b.root_id)=(team_decision_budget.scope_id,team_decision_budget.root_id)));
CREATE TRIGGER fixed BEFORE UPDATE ON team_decision_budget FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE TABLE team_budget_stop (
    scope_id bigint,
    root_id bigint NOT NULL,
    task_id bigint,
    attempt_no integer,
    reason text NOT NULL CHECK (reason IN ('queue','attempt_active','goal_active')),
    step_no integer CHECK (step_no>0),
    stopped_at timestamptz NOT NULL,
    PRIMARY KEY (scope_id,task_id,attempt_no),
    FOREIGN KEY (scope_id,root_id) REFERENCES team_budget ON DELETE CASCADE,
    FOREIGN KEY (scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE
);
ALTER TABLE team_budget_stop ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON team_budget_stop USING (EXISTS (SELECT FROM team_budget b
    WHERE (b.scope_id,b.root_id)=(team_budget_stop.scope_id,team_budget_stop.root_id)));

CREATE FUNCTION team_now() RETURNS timestamptz LANGUAGE sql VOLATILE SET search_path=pg_catalog AS $$
    SELECT clock_timestamp()
$$;
REVOKE ALL ON FUNCTION team_now() FROM PUBLIC;

CREATE FUNCTION team_seed_clock() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    INSERT INTO public.team_interval(scope_id,root_id,task_id,attempt_no,phase,began_at)
    SELECT scope_id,root_id,task_id,attempt_no,'queue',greatest(ready_at,public.team_now())
    FROM public.task WHERE (scope_id,root_id)=(NEW.scope_id,NEW.root_id) AND state='ready';
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION team_seed_clock() FROM PUBLIC;
CREATE TRIGGER team_seed_clock AFTER INSERT ON team_budget FOR EACH ROW EXECUTE FUNCTION team_seed_clock();

CREATE FUNCTION team_record_clock() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    instant timestamptz;
    next_phase text;
BEGIN
    IF TG_OP='UPDATE' AND (NEW.state,NEW.attempt_no,NEW.lease_epoch)=(OLD.state,OLD.attempt_no,OLD.lease_epoch) THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (SELECT FROM public.team_budget b WHERE (b.scope_id,b.root_id)=(NEW.scope_id,NEW.root_id)) THEN
        RETURN NULL;
    END IF;
    instant := CASE WHEN NEW.state='running' THEN NEW.claimed_at ELSE public.team_now() END;
    IF TG_OP='UPDATE' THEN
        UPDATE public.team_interval SET ended_at=greatest(began_at,
            CASE WHEN phase='active' THEN least(instant,OLD.due) ELSE instant END)
        WHERE (scope_id,task_id)=(NEW.scope_id,NEW.task_id) AND ended_at IS NULL;
        IF OLD.state='running' AND OLD.due<instant THEN
            INSERT INTO public.team_interval(scope_id,root_id,task_id,attempt_no,phase,began_at,ended_at)
            VALUES(NEW.scope_id,NEW.root_id,NEW.task_id,OLD.attempt_no,'queue',OLD.due,instant);
            IF NEW.state='running' THEN
                UPDATE public.execution_budget SET started_at=started_at+(instant-OLD.due)
                WHERE (scope_id,task_id)=(NEW.scope_id,NEW.task_id) AND stopped_at IS NULL;
            END IF;
        END IF;
    END IF;
    next_phase := CASE NEW.state WHEN 'ready' THEN 'queue' WHEN 'running' THEN 'active'
        WHEN 'waiting' THEN 'external' END;
    IF next_phase IS NOT NULL THEN
        INSERT INTO public.team_interval(scope_id,root_id,task_id,attempt_no,phase,began_at)
        VALUES(NEW.scope_id,NEW.root_id,NEW.task_id,NEW.attempt_no,next_phase,
            CASE WHEN NEW.state='ready' THEN greatest(instant,NEW.ready_at) ELSE instant END);
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION team_record_clock() FROM PUBLIC;
CREATE TRIGGER team_record_clock AFTER INSERT OR UPDATE OF state,attempt_no,lease_epoch ON task
    FOR EACH ROW EXECUTE FUNCTION team_record_clock();

CREATE FUNCTION team_user_wait() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    UPDATE public.team_interval SET phase='user'
    WHERE (scope_id,task_id,attempt_no)=(NEW.scope_id,NEW.task_id,NEW.attempt_no)
      AND phase='external' AND ended_at IS NULL;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION team_user_wait() FROM PUBLIC;
CREATE TRIGGER team_user_wait AFTER INSERT ON question FOR EACH ROW EXECUTE FUNCTION team_user_wait();

CREATE FUNCTION team_pause_dependency(sid bigint,tid bigint) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    UPDATE public.team_interval p SET phase='dependency' FROM public.task t
    WHERE (p.scope_id,p.task_id,p.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
      AND (p.scope_id,p.task_id,p.phase)=(sid,tid,'external') AND p.ended_at IS NULL AND t.state='waiting'
      AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND EXISTS (SELECT FROM public.membership m WHERE m.scope_id=sid AND m.enabled)
$$;
REVOKE ALL ON FUNCTION team_pause_dependency(bigint,bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION continue_active_clock() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF NEW.state='ready' AND EXISTS (SELECT FROM public.team_budget b
        WHERE (b.scope_id,b.root_id)=(NEW.scope_id,NEW.root_id)) THEN RETURN NULL; END IF;
    UPDATE public.execution_budget SET started_at=started_at+(clock_timestamp()-stopped_at),stopped_at=NULL
    WHERE (scope_id,task_id)=(NEW.scope_id,NEW.task_id) AND stopped_at IS NOT NULL;
    RETURN NULL;
END $$;

CREATE FUNCTION team_elapsed(intervals tstzmultirange) RETURNS bigint
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog AS $$
    SELECT coalesce(floor(sum(extract(epoch FROM upper(part)-lower(part))*1000)),0)::bigint FROM unnest(intervals) part
$$;
REVOKE ALL ON FUNCTION team_elapsed(tstzmultirange) FROM PUBLIC;

-- Include expired leases only through their due date. A new claimant records the intervening queue gap.
CREATE FUNCTION team_periods(sid bigint,rid bigint,at_time timestamptz)
RETURNS TABLE(task_id bigint,attempt_no integer,phase text,span tstzrange)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT p.task_id,p.attempt_no,p.phase,tstzrange(p.began_at,greatest(p.began_at,
        coalesce(p.ended_at,CASE WHEN p.phase='active' THEN least(t.due,at_time) ELSE at_time END)),'[)')
    FROM public.team_interval p JOIN public.task t USING(scope_id,task_id)
    WHERE (p.scope_id,p.root_id)=(sid,rid)
    UNION ALL
    SELECT t.task_id,t.attempt_no,'queue',tstzrange(t.due,at_time,'[)')
    FROM public.task t WHERE (t.scope_id,t.root_id,t.state)=(sid,rid,'running') AND t.due<at_time
$$;
REVOKE ALL ON FUNCTION team_periods(bigint,bigint,timestamptz) FROM PUBLIC;

CREATE FUNCTION team_clock_status(sid bigint,tid bigint)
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
    SELECT budget.active_seconds*1000-public.team_elapsed(range_agg(span) FILTER (WHERE phase='active')),
           budget.attempt_seconds*1000-public.team_elapsed(range_agg(span) FILTER (WHERE phase='active' AND
               (task_id,attempt_no)=(tid,job.attempt_no)))
        INTO goal_remaining_ms,attempt_remaining_ms FROM public.team_periods(sid,job.root_id,instant) intervals;
    IF job.state='ready' THEN
        SELECT began_at INTO queued_since FROM public.team_interval WHERE (scope_id,task_id)=(sid,tid) AND ended_at IS NULL;
    ELSIF job.state='running' AND job.due<=instant THEN
        queued_since := job.due;
    END IF;
    queue_remaining_ms := budget.queue_seconds*1000-greatest(0,floor(extract(epoch FROM instant-queued_since)*1000)::bigint);
    IF goal_remaining_ms<=0 THEN reason:='goal_active';
    ELSIF attempt_remaining_ms<=0 THEN reason:='attempt_active';
    ELSIF queued_since IS NOT NULL AND queue_remaining_ms<=0 THEN reason:='queue';
    ELSIF queued_since IS NOT NULL THEN
        SELECT count(*) INTO busy FROM public.task t
        WHERE (t.scope_id,t.root_id,t.state)=(sid,job.root_id,'running') AND t.due>instant;
        IF busy>=budget.parallel THEN reason:='parallel'; END IF;
    END IF;
    RETURN NEXT;
END $$;
REVOKE ALL ON FUNCTION team_clock_status(bigint,bigint) FROM PUBLIC;

CREATE FUNCTION team_clip_lease() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    budget record;
BEGIN
    SELECT * INTO budget FROM public.team_clock_status(NEW.scope_id,NEW.task_id);
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF budget.reason IS NOT NULL THEN
        RAISE EXCEPTION 'team budget prevents dispatch' USING ERRCODE='23514',CONSTRAINT='team_dispatch_budget';
    END IF;
    NEW.due := least(NEW.due,(CASE WHEN NEW.lease_epoch<>OLD.lease_epoch THEN NEW.claimed_at ELSE clock_timestamp() END)+
        least(budget.goal_remaining_ms,budget.attempt_remaining_ms)*interval '1 millisecond');
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION team_clip_lease() FROM PUBLIC;
CREATE TRIGGER team_clip_lease BEFORE UPDATE OF state,due,lease_epoch ON task
    FOR EACH ROW WHEN (NEW.state='running') EXECUTE FUNCTION team_clip_lease();

CREATE FUNCTION team_expire(sid bigint,tid bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    job public.task;
    root public.root_task;
    budget record;
    stopped_step integer;
    notice bigint;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint THEN RETURN false; END IF;
    SELECT * INTO job FROM public.task WHERE (scope_id,task_id)=(sid,tid) FOR UPDATE SKIP LOCKED;
    IF NOT FOUND OR job.state NOT IN ('ready','running') THEN RETURN false; END IF;
    SELECT * INTO root FROM public.root_task WHERE (scope_id,root_id)=(sid,job.root_id) FOR UPDATE;
    IF root.state<>'active' OR (root.revision_no,root.stop_epoch) IS DISTINCT FROM (job.revision_no,job.stop_epoch) THEN
        RETURN false;
    END IF;
    SELECT * INTO budget FROM public.team_clock_status(sid,tid);
    IF NOT FOUND OR budget.reason IS NULL OR budget.reason='parallel' THEN RETURN false; END IF;
    SELECT max(step_no) INTO stopped_step FROM public.step
        WHERE (scope_id,task_id,attempt_no)=(sid,tid,job.attempt_no);
    INSERT INTO public.team_budget_stop VALUES(sid,root.root_id,tid,job.attempt_no,budget.reason,stopped_step,public.team_now());
    UPDATE public.task SET state='failed',holder=NULL,claimed_at=NULL,due=NULL WHERE (scope_id,task_id)=(sid,tid);
    UPDATE public.outbox SET consumed_at=clock_timestamp()
        WHERE (scope_id,task_id,attempt_no)=(sid,tid,job.attempt_no) AND action='dispatch' AND consumed_at IS NULL;
    INSERT INTO public.event(scope_id,task_id,attempt_no,lease_epoch,kind)
        VALUES(sid,tid,job.attempt_no,nullif(job.lease_epoch,0),'task.failed') RETURNING event_id INTO notice;
    INSERT INTO public.expert_output(scope_id,task_id,attempt_no,event_id,failure)
        VALUES(sid,tid,job.attempt_no,notice,'budget_exhausted');
    -- The coordinator owns completion of a live tree. A root without siblings can stop here.
    IF NOT EXISTS (SELECT FROM public.task t WHERE (t.scope_id,t.root_id,t.revision_no)=(sid,root.root_id,root.revision_no)
        AND t.state IN ('ready','running','waiting')) AND EXISTS (
            SELECT FROM public.task t JOIN public.team_budget_stop b USING(scope_id,root_id,task_id,attempt_no)
            WHERE (t.scope_id,t.root_id,t.revision_no,t.state)=(sid,root.root_id,root.revision_no,'failed')
              AND NOT EXISTS (SELECT FROM public.task_edge d WHERE (d.scope_id,d.target_id,d.kind)=(sid,t.task_id,'delegate'))
    ) THEN
        UPDATE public.root_task SET state='failed' WHERE (scope_id,root_id)=(sid,root.root_id);
    END IF;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION team_expire(bigint,bigint) FROM PUBLIC;

CREATE FUNCTION team_clock_read(sid bigint,rid bigint)
RETURNS TABLE(task_id bigint,attempt_no integer,queue_ms bigint,active_ms bigint,user_ms bigint,external_ms bigint)
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT p.task_id,p.attempt_no,public.team_elapsed(range_agg(p.span) FILTER (WHERE p.phase='queue')),
           public.team_elapsed(range_agg(p.span) FILTER (WHERE p.phase='active')),
           public.team_elapsed(range_agg(p.span) FILTER (WHERE p.phase='user')),
           public.team_elapsed(range_agg(p.span) FILTER (WHERE p.phase='external'))
    FROM public.team_periods(sid,rid,public.team_now()) p
    WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint AND EXISTS
       (SELECT FROM public.membership WHERE scope_id=sid AND enabled)
    GROUP BY GROUPING SETS ((),(p.task_id,p.attempt_no)) ORDER BY p.task_id NULLS FIRST,p.attempt_no
$$;
REVOKE ALL ON FUNCTION team_clock_read(bigint,bigint) FROM PUBLIC;

CREATE VIEW team_expiry_candidates WITH (security_barrier=true) AS
    SELECT c.scope_id,c.org_id,c.workspace_id,c.principal_id,c.task_id,c.eligible_at
    FROM scheduler_candidates c JOIN task t USING(scope_id,task_id)
    JOIN team_budget b ON (b.scope_id,b.root_id)=(t.scope_id,t.root_id)
    LEFT JOIN team_interval p ON (p.scope_id,p.task_id,p.phase)=(t.scope_id,t.task_id,'queue') AND p.ended_at IS NULL
    WHERE c.action='dispatch' AND (c.recovering OR p.began_at+b.queue_seconds*interval '1 second'<=statement_timestamp());
REVOKE ALL ON team_expiry_candidates FROM PUBLIC;

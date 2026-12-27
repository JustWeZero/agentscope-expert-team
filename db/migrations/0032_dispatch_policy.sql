ALTER TABLE queue_policy
    ADD COLUMN priority integer NOT NULL DEFAULT 0,
    ADD COLUMN pool_id uuid,
    ADD CHECK (pool_id IS NULL OR isolation = 'sandbox');
DROP TRIGGER fixed ON queue_policy;
CREATE TRIGGER fixed BEFORE UPDATE ON queue_policy FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('enabled','queue_limit','run_limit','isolation','priority','pool_id');

-- Only the first transmission for a lease generation records its eligibility time.
ALTER TABLE event ADD COLUMN dispatch_eligible_at timestamptz,
    ADD CHECK (dispatch_eligible_at IS NULL OR
               (kind = 'task.transmitted' AND lease_epoch IS NOT NULL));

CREATE FUNCTION executor_compatible(x public.executor, p public.queue_policy) RETURNS boolean
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT x.v = 1 AND x.capability = 'direct' AND x.isolation IN ('probe','sandbox')
       AND x.isolation = p.isolation AND (p.pool_id IS NULL OR p.pool_id = x.pool_id)
$$;
REVOKE ALL ON FUNCTION executor_compatible(public.executor,public.queue_policy) FROM PUBLIC;

CREATE VIEW scheduler_waiting AS
    SELECT m.org_id,m.workspace_id,t.ready_at
    FROM task t
    JOIN membership m USING(scope_id)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN resource_version v USING(scope_id,resource_id,version)
    WHERE t.state='ready' AND m.enabled AND r.state='active' AND v.revoked_at IS NULL;
REVOKE ALL ON scheduler_waiting FROM PUBLIC;

CREATE OR REPLACE FUNCTION admission_status() RETURNS TABLE (available boolean, queue_full boolean)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    policy public.queue_policy;
BEGIN
    SELECT q.* INTO policy FROM public.queue_policy q
        JOIN public.membership m USING(org_id,workspace_id)
        WHERE m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.enabled AND q.enabled FOR UPDATE OF q;
    IF NOT FOUND THEN
        RETURN;
    END IF;

    -- Use the next READ COMMITTED snapshot after locking the space policy.
    RETURN QUERY SELECT
        EXISTS (SELECT FROM public.executor x WHERE x.isolation=policy.isolation
                AND public.executor_compatible(x,policy) AND x.expires_at>clock_timestamp()),
        (SELECT count(*)>=policy.queue_limit FROM public.scheduler_waiting q
         WHERE (q.org_id,q.workspace_id)=(policy.org_id,policy.workspace_id));
END $$;

CREATE OR REPLACE FUNCTION matching_executor(r bigint,vno integer) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM public.membership m JOIN public.queue_policy p USING(org_id,workspace_id)
        JOIN public.executor x USING(isolation)
        WHERE m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.enabled AND p.enabled AND public.executor_compatible(x,p)
          AND x.expires_at>clock_timestamp() AND x.agent_ready=EXISTS (
              SELECT FROM public.model_binding b
              WHERE (b.scope_id,b.resource_id,b.version)=(m.scope_id,r,vno)
          )
    )
$$;

CREATE OR REPLACE VIEW scheduler_candidates AS
    SELECT scope_id,org_id,workspace_id,principal_id,task_id,
           CASE WHEN o.action='cancel' THEN e.occurred_at
                ELSE coalesce(t.due,t.ready_at) END AS eligible_at,
           o.action,
           EXISTS (SELECT FROM model_binding b WHERE (b.scope_id,b.resource_id,b.version)=
                   (t.scope_id,t.resource_id,t.version)) AS requires_agent,
           t.state='running' AS recovering
    FROM task t
    JOIN scheduler_scope USING(scope_id)
    JOIN root_task r USING(scope_id,root_id,revision_no)
    JOIN attempt USING(scope_id,task_id,attempt_no)
    JOIN outbox o USING(scope_id,task_id,attempt_no)
    JOIN event e USING(scope_id,task_id,attempt_no,event_id)
    JOIN resource_version v USING(scope_id,resource_id,version)
    JOIN resource x USING(scope_id,resource_id)
    WHERE o.action_version='v1:' || r.revision_no || ':' || r.stop_epoch AND (
        (o.action='dispatch' AND e.kind='task.submitted' AND r.state='active'
         AND r.stop_epoch=t.stop_epoch AND x.kind='agent' AND v.revoked_at IS NULL
         AND ((t.state='ready' AND o.consumed_at IS NULL AND t.ready_at<=statement_timestamp())
           OR (t.state='running' AND o.consumed_at IS NOT NULL AND t.due<=statement_timestamp())))
        OR (o.action='cancel' AND e.kind='task.cancelled' AND o.consumed_at IS NULL
            AND t.state='cancelled' AND r.state='cancelled' AND r.stop_epoch-1=t.stop_epoch)
    );

CREATE VIEW scheduler_queue_status AS
    SELECT p.org_id,p.workspace_id,p.enabled,p.priority,p.isolation,p.pool_id,p.queue_limit,p.run_limit,
           waiting.queued,waiting.oldest_queued_age,candidates.ready_to_dispatch,
           candidates.awaiting_takeover,leases.running,
           slots.healthy_basic_slots,slots.idle_basic_slots,
           slots.healthy_agent_slots,slots.idle_agent_slots
    FROM queue_policy p
    CROSS JOIN LATERAL (
        SELECT count(*) AS queued,
               statement_timestamp()-min(ready_at) FILTER (WHERE ready_at<=statement_timestamp()) AS oldest_queued_age
        FROM scheduler_waiting q WHERE (q.org_id,q.workspace_id)=(p.org_id,p.workspace_id)
    ) waiting
    CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE NOT recovering) AS ready_to_dispatch,
               count(*) FILTER (WHERE recovering) AS awaiting_takeover
        FROM scheduler_candidates c WHERE (c.org_id,c.workspace_id)=(p.org_id,p.workspace_id)
          AND c.action='dispatch'
    ) candidates
    CROSS JOIN LATERAL (
        SELECT count(*) AS running FROM active_leases l
        WHERE (l.org_id,l.workspace_id)=(p.org_id,p.workspace_id)
    ) leases
    CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE NOT agent_ready) AS healthy_basic_slots,
               count(*) FILTER (WHERE NOT agent_ready AND free) AS idle_basic_slots,
               count(*) FILTER (WHERE agent_ready) AS healthy_agent_slots,
               count(*) FILTER (WHERE agent_ready AND free) AS idle_agent_slots
        FROM (
            SELECT x.agent_ready,NOT EXISTS (
                SELECT FROM active_leases l WHERE l.holder=x.holder::text
            ) AS free
            FROM executor x WHERE x.isolation=p.isolation AND executor_compatible(x,p)
              AND x.expires_at>statement_timestamp()
        ) compatible
    ) slots;

CREATE VIEW scheduler_dispatch_timing AS
    SELECT m.org_id,m.workspace_id,e.task_id,e.attempt_no,e.lease_epoch,
           min(e.dispatch_eligible_at) AS eligible_at,
           min(e.occurred_at) FILTER (WHERE e.kind='task.transmitted') AS transmitted_at,
           min(e.occurred_at) FILTER (WHERE e.kind='task.claimed') AS claimed_at,
           min(e.occurred_at) FILTER (WHERE e.kind='task.started') AS started_at
    FROM event e JOIN membership m USING(scope_id)
    WHERE e.lease_epoch IS NOT NULL AND e.kind IN ('task.transmitted','task.claimed','task.started')
    GROUP BY m.org_id,m.workspace_id,e.scope_id,e.task_id,e.attempt_no,e.lease_epoch;

REVOKE ALL ON scheduler_queue_status,scheduler_dispatch_timing FROM PUBLIC;

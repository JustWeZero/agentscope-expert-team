CREATE TABLE queue_policy (
    org_id bigint,
    workspace_id bigint,
    enabled boolean NOT NULL DEFAULT false,
    queue_limit integer NOT NULL CHECK (queue_limit > 0),
    run_limit integer NOT NULL CHECK (run_limit > 0),
    isolation nonempty NOT NULL,
    PRIMARY KEY (org_id, workspace_id),
    FOREIGN KEY (org_id, workspace_id) REFERENCES workspace
);
CREATE TRIGGER fixed BEFORE UPDATE ON queue_policy FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('enabled','queue_limit','run_limit','isolation');

CREATE TABLE executor (
    holder uuid PRIMARY KEY,
    token_hash digest256 NOT NULL UNIQUE,
    v integer NOT NULL CHECK (v > 0),
    capability nonempty NOT NULL,
    isolation nonempty NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX executor_expiry ON executor (expires_at);

ALTER TABLE event ADD COLUMN lease_epoch bigint CHECK (lease_epoch > 0);
CREATE UNIQUE INDEX lease_events ON event (scope_id, task_id, attempt_no, kind, lease_epoch)
    WHERE lease_epoch IS NOT NULL;

CREATE FUNCTION admission_status() RETURNS TABLE (available boolean, queue_full boolean)
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    policy public.queue_policy;
BEGIN
    SELECT q.* INTO policy FROM public.queue_policy q
        JOIN public.membership m USING (org_id, workspace_id)
        WHERE m.scope_id = nullif(current_setting('app.scope_id', true),'')::bigint
          AND m.enabled AND q.enabled FOR UPDATE OF q;
    IF NOT FOUND THEN
        RETURN;
    END IF;

    -- Take a fresh READ COMMITTED snapshot after waiting for other admissions or claims.
    RETURN QUERY SELECT
        EXISTS (SELECT FROM public.executor
                WHERE v = 1 AND capability = 'direct' AND isolation = 'probe'
                  AND isolation = policy.isolation AND expires_at > clock_timestamp()),
        (SELECT count(*) >= policy.queue_limit FROM public.task t
            JOIN public.membership m USING (scope_id)
            JOIN public.root_task r USING (scope_id, root_id, revision_no, stop_epoch)
            JOIN public.resource_version v USING (scope_id, resource_id, version)
            WHERE m.org_id = policy.org_id AND m.workspace_id = policy.workspace_id
              AND t.state = 'ready' AND m.enabled AND r.state = 'active'
              AND v.revoked_at IS NULL);
END $$;
REVOKE ALL ON FUNCTION admission_status() FROM PUBLIC;

CREATE VIEW scheduler_scope AS
    SELECT scope_id, org_id, workspace_id, principal_id FROM membership WHERE enabled;

CREATE VIEW active_leases AS
    SELECT org_id, workspace_id, holder, due
    FROM task JOIN membership USING (scope_id)
    WHERE state = 'running' AND due > statement_timestamp();

CREATE VIEW scheduler_candidates AS
    SELECT scope_id, org_id, workspace_id, principal_id, task_id,
           CASE WHEN o.action = 'cancel' THEN e.occurred_at
                ELSE coalesce(t.due, t.ready_at) END AS eligible_at,
           o.action
    FROM task t
    JOIN scheduler_scope USING (scope_id)
    JOIN root_task r USING (scope_id, root_id, revision_no)
    JOIN attempt USING (scope_id, task_id, attempt_no)
    JOIN outbox o USING (scope_id, task_id, attempt_no)
    JOIN event e USING (scope_id, task_id, attempt_no, event_id)
    JOIN resource_version v USING (scope_id, resource_id, version)
    JOIN resource x USING (scope_id, resource_id)
    WHERE o.action_version = 'v1:' || r.revision_no || ':' || r.stop_epoch
      AND (
        (o.action = 'dispatch' AND e.kind = 'task.submitted'
         AND r.state = 'active' AND r.stop_epoch = t.stop_epoch
         AND x.kind = 'agent' AND v.revoked_at IS NULL
         AND ((t.state = 'ready' AND o.consumed_at IS NULL AND t.ready_at <= clock_timestamp())
           OR (t.state = 'running' AND o.consumed_at IS NOT NULL AND t.due <= clock_timestamp())))
        OR
        (o.action = 'cancel' AND e.kind = 'task.cancelled' AND o.consumed_at IS NULL
         AND t.state = 'cancelled' AND r.state = 'cancelled' AND r.stop_epoch - 1 = t.stop_epoch)
      );
REVOKE ALL ON scheduler_scope, active_leases, scheduler_candidates FROM PUBLIC;

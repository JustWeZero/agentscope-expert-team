-- Install only in a dedicated deployment database, after the schema migrations.
CREATE OR REPLACE FUNCTION initialize_sandbox_queue() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    INSERT INTO public.queue_policy(org_id,workspace_id,enabled,queue_limit,run_limit,isolation,pool_id)
    VALUES (NEW.org_id,NEW.workspace_id,true,100,4,'sandbox',TG_ARGV[0]::uuid)
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION initialize_sandbox_queue() FROM PUBLIC;

CREATE OR REPLACE VIEW deployment_slots AS
SELECT pool_id, slot_id, expires_at
FROM executor
WHERE isolation='sandbox' AND v=1 AND capability='direct' AND agent_ready
  AND expires_at>statement_timestamp();

CREATE OR REPLACE VIEW deployment_queue AS
SELECT q.workspace_id, q.enabled, q.pool_id, q.queue_limit, q.run_limit, q.priority,
       q.queued, floor(extract(epoch FROM q.oldest_queued_age))::int AS oldest_seconds,
       q.ready_to_dispatch, q.awaiting_takeover, q.running, q.healthy_agent_slots, q.idle_agent_slots,
       q.isolation='sandbox' AND q.healthy_agent_slots>0 AS compatible
FROM scheduler_queue_status q JOIN workspace w USING(org_id,workspace_id)
WHERE w.archived_at IS NULL;

CREATE OR REPLACE VIEW deployment_activity AS
SELECT
    (SELECT count(*) FROM operation WHERE observation IN ('prepared','sending','accepted','unknown')) AS unresolved,
    (SELECT count(*) FROM operation WHERE observation='unknown') AS unknown,
    (SELECT count(*) FROM verification) AS verification,
    (SELECT count(*) FROM execution_wait w
        JOIN task t USING(scope_id,task_id,attempt_no,revision_no,root_id)
        JOIN root_task r USING(scope_id,root_id,revision_no)
        WHERE w.resumed_epoch IS NULL AND w.ready_at IS NULL
          AND t.state='waiting' AND t.lease_epoch=w.parked_epoch
          AND r.stop_epoch=t.stop_epoch AND r.state IN ('active','waiting')) AS waiting,
    (SELECT count(*) FROM team_budget_stop) AS budget_stops,
    (SELECT count(*) FROM external_job WHERE state IN ('accepted','running')) AS tracking,
    (SELECT count(*) FROM external_job WHERE state IN ('unknown','timed_out','failed')) AS job_errors,
    (SELECT max(accepted_at) FROM external_job) AS accepted_at,
    (SELECT max(observed_at) FROM external_job) AS observed_at,
    (SELECT max(completed_at) FROM external_job) AS completed_at;

CREATE OR REPLACE VIEW deployment_calls AS
SELECT outcome, input_tokens, output_tokens, estimated,
       coalesce(provider_ms, extract(epoch FROM coalesce(finished_at,statement_timestamp())-started_at)*1000) AS elapsed_ms
FROM model_call WHERE started_at>=statement_timestamp()-interval '24 hours';

GRANT USAGE ON SCHEMA public TO aet_monitor;
GRANT SELECT ON deployment_slots, deployment_queue, deployment_activity, deployment_calls TO aet_monitor;
GRANT EXECUTE ON FUNCTION executor_compatible(executor,queue_policy) TO aet_monitor;

CREATE TABLE IF NOT EXISTS deployment_admission (
    singleton boolean PRIMARY KEY CHECK (singleton),
    accepting boolean NOT NULL
);
INSERT INTO deployment_admission VALUES(true,true) ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION deployment_accepting() RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT accepting FROM public.deployment_admission WHERE singleton FOR SHARE
$$;
REVOKE ALL ON FUNCTION deployment_accepting() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION deployment_accepting() TO aet_tasks;
GRANT SELECT ON deployment_admission TO aet_monitor;

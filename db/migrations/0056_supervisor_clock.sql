-- The first supervisor creates its budget and seeds the existing task's clock.
-- Subsequent revisions already have a budget when team_record_clock runs.
ALTER TRIGGER freeze_supervisor ON task RENAME TO team_supervisor_snapshot;

-- chat_target reads the caller's private catalogue. Give the runner access
-- only to the projected, pinned candidates, never to received_items itself.
CREATE FUNCTION pinned_candidates(sid bigint, tid bigint)
RETURNS SETOF supervisor_candidates
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT * FROM public.supervisor_candidates
    WHERE (scope_id,task_id)=(sid,tid)
      AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
$$;
REVOKE ALL ON FUNCTION pinned_candidates(bigint,bigint) FROM PUBLIC;

-- Waking a parked child invokes guard_task, which resolves the task tables.
ALTER FUNCTION wake_dependents() SET search_path=pg_catalog,public,pg_temp;

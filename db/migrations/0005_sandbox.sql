ALTER TABLE executor
    ADD COLUMN pool_id uuid,
    ADD COLUMN slot_id uuid,
    ADD UNIQUE (pool_id, slot_id),
    ADD CHECK ((pool_id IS NOT NULL) = (isolation = 'sandbox')
           AND (slot_id IS NOT NULL) = (isolation = 'sandbox'));

CREATE OR REPLACE FUNCTION admission_status() RETURNS TABLE (available boolean, queue_full boolean)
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
                WHERE v = 1 AND capability = 'direct' AND isolation IN ('probe', 'sandbox')
                  AND isolation = policy.isolation AND expires_at > clock_timestamp()),
        (SELECT count(*) >= policy.queue_limit FROM public.task t
            JOIN public.membership m USING (scope_id)
            JOIN public.root_task r USING (scope_id, root_id, revision_no, stop_epoch)
            JOIN public.resource_version v USING (scope_id, resource_id, version)
            WHERE m.org_id = policy.org_id AND m.workspace_id = policy.workspace_id
              AND t.state = 'ready' AND m.enabled AND r.state = 'active'
              AND v.revoked_at IS NULL);
END $$;

CREATE FUNCTION lock_mcp_publication(k bigint,v integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM FROM public.mcp_publication p
        JOIN public.membership m ON (m.scope_id,m.org_id,m.workspace_id)=(p.scope_id,p.org_id,p.workspace_id)
        JOIN public.workspace w ON (w.org_id,w.workspace_id)=(m.org_id,m.workspace_id)
        WHERE (p.connection_id,p.version)=(k,v) AND p.disabled_at IS NULL
          AND p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.enabled AND w.archived_at IS NULL FOR SHARE OF p,m;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION lock_mcp_publication(bigint,integer) FROM PUBLIC;

CREATE FUNCTION seal_mcp_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.response <> '{"pending":true}'::jsonb OR NEW.response ? 'pending' THEN
        RAISE EXCEPTION 'receipt already sealed' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER seal BEFORE UPDATE ON mcp_receipt
    FOR EACH ROW EXECUTE FUNCTION seal_mcp_receipt();

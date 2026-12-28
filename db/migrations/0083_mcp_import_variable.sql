CREATE FUNCTION mcp_import_variable(sid bigint, var text, destination text)
RETURNS TABLE(id bigint, org bigint, workspace bigint, owner bigint, name text, version integer, sealed bytea)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT v.variable_id,v.org_id,v.workspace_id,v.owner_id,v.name,v.version,g.ciphertext
    FROM public.membership m JOIN public.workspace w USING(org_id,workspace_id)
    JOIN LATERAL (
        SELECT * FROM public.runtime_variable x WHERE x.org_id=m.org_id AND x.name=var
          AND (x.owner_id IS NULL OR (x.owner_id,x.workspace_id)=(m.principal_id,m.workspace_id))
        ORDER BY x.owner_id NULLS LAST LIMIT 1 FOR SHARE
    ) v ON true
    JOIN public.runtime_variable_grant g ON (g.variable_id,g.workspace_id,g.host)=(v.variable_id,m.workspace_id,destination)
    WHERE m.scope_id=sid AND sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND w.archived_at IS NULL
$$;
REVOKE ALL ON FUNCTION mcp_import_variable(bigint,text,text) FROM PUBLIC;

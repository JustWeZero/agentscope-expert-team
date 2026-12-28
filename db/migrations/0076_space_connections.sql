CREATE POLICY manage_space ON mcp_connection USING (
    scope_id IS NULL AND in_space(org_id,workspace_id,true)
);
CREATE POLICY use_space ON mcp_publication FOR SELECT USING (
    scope_id IS NULL AND in_space(org_id,workspace_id,false)
);
CREATE POLICY manage_space ON mcp_publication USING (
    scope_id IS NULL AND in_space(org_id,workspace_id,true)
) WITH CHECK (
    scope_id IS NULL AND in_space(org_id,workspace_id,true)
    AND EXISTS (SELECT FROM mcp_connection c WHERE c.id=connection_id AND c.scope_id IS NULL)
);

CREATE OR REPLACE FUNCTION lock_mcp_publication(k bigint,v integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM FROM public.mcp_publication p
        JOIN public.membership m ON (m.org_id,m.workspace_id)=(p.org_id,p.workspace_id)
        JOIN public.workspace w ON (w.org_id,w.workspace_id)=(m.org_id,m.workspace_id)
        WHERE (p.connection_id,p.version)=(k,v) AND p.disabled_at IS NULL
          AND (p.scope_id=m.scope_id OR (p.scope_id IS NULL AND w.kind<>'personal'))
          AND m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.enabled AND w.archived_at IS NULL FOR SHARE OF p,m;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION lock_mcp_publication(bigint,integer) FROM PUBLIC;

-- A workspace administrator sees totals, never private definition names or owners.
CREATE FUNCTION mcp_impact(k bigint,v integer) RETURNS TABLE(personal bigint,shared bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH target AS (
        SELECT p.org_id,p.workspace_id,p.scope_id,
            jsonb_build_object('origin',CASE WHEN p.scope_id IS NULL THEN 'shared' ELSE 'personal' END,
                'id',k::text,'version',v) AS ref
        FROM public.mcp_publication p WHERE (p.connection_id,p.version)=(k,v)
          AND (p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
              OR (p.scope_id IS NULL AND public.in_space(p.org_id,p.workspace_id,true)))
    )
    SELECT (SELECT count(DISTINCT d.agent_id)
        FROM public.agent_draft_revision r JOIN public.agent_draft d USING(scope_id,agent_id)
        JOIN public.membership m USING(scope_id)
        WHERE (m.org_id,m.workspace_id)=(t.org_id,t.workspace_id)
          AND (t.scope_id IS NULL OR t.scope_id=d.scope_id) AND NOT d.space_trial
          AND r.content->'connection' @> t.ref AND (d.revision=r.revision OR EXISTS (
            SELECT FROM public.agent_publication a WHERE (a.scope_id,a.agent_id,a.source_revision)=
              (r.scope_id,r.agent_id,r.revision) AND a.disabled_at IS NULL))),
        (SELECT count(DISTINCT r.agent_id)
        FROM public.space_agent_revision r JOIN public.space_agent d USING(org_id,workspace_id,agent_id)
        WHERE (r.org_id,r.workspace_id)=(t.org_id,t.workspace_id) AND r.content->'connection' @> t.ref
          AND (d.revision=r.revision OR EXISTS (SELECT FROM public.space_agent_publication a
              WHERE (a.agent_id,a.source_revision)=(r.agent_id,r.revision) AND a.disabled_at IS NULL)))
    FROM target t
$$;
REVOKE ALL ON FUNCTION mcp_impact(bigint,integer) FROM PUBLIC;

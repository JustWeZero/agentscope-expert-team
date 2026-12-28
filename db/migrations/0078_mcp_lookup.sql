-- Keep the connection graph out of the native draft list plan. Only bound
-- external releases need the per-member credential and publication checks.
CREATE FUNCTION active_mcp_version(sid bigint,rid bigint,v integer) RETURNS boolean
LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (SELECT FROM public.mcp_release x
        WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
          AND (x.scope_id,x.resource_id,x.version)=(sid,rid,v) AND x.available)
$$;
REVOKE ALL ON FUNCTION active_mcp_version(bigint,bigint,integer) FROM PUBLIC;

CREATE OR REPLACE VIEW agent_publication_state WITH (security_barrier=true) AS
    SELECT p.scope_id,p.agent_id,p.version,
           p.disabled_at IS NULL AND (
               (d.kind='external' AND (p.resource_id IS NULL OR active_mcp_version(p.scope_id,p.resource_id,p.version)))
               OR (b.resource_id IS NOT NULL AND b.revoked_at IS NULL
                   AND m.revoked_at IS NULL AND e.revoked_at IS NULL AND f.available IS TRUE)
           ) AS available
    FROM agent_publication p JOIN agent_draft d USING(scope_id,agent_id)
    JOIN membership a ON a.scope_id=p.scope_id JOIN workspace w USING(org_id,workspace_id)
    LEFT JOIN model_binding b ON (b.scope_id,b.resource_id,b.version)=(p.scope_id,p.resource_id,p.version)
    LEFT JOIN resource_version e ON (e.scope_id,e.resource_id,e.version)=(p.scope_id,p.resource_id,p.version)
    LEFT JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(p.scope_id,b.model_id,b.model_version)
    LEFT JOIN frozen_agent f ON (f.scope_id,f.resource_id,f.version)=(p.scope_id,p.resource_id,p.version)
    WHERE p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND a.enabled AND w.archived_at IS NULL;

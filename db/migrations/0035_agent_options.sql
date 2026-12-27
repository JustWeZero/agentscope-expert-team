-- Publish only display metadata for the active member's deployed copies.
CREATE FUNCTION available_presets() RETURNS TABLE(
    agent_id bigint, agent_version integer, name text, model_id bigint,
    model_version integer, context_limit integer, mode text
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT b.resource_id,b.version,a.name::text,b.model_id,b.model_version,b.context_limit,b.mode
    FROM public.model_binding b
    JOIN public.resource a ON (a.scope_id,a.resource_id)=(b.scope_id,b.resource_id) AND a.kind='agent'
    JOIN public.resource_version v ON (v.scope_id,v.resource_id,v.version)=(b.scope_id,b.resource_id,b.version)
    JOIN public.resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN public.membership s ON s.scope_id=b.scope_id
    JOIN public.workspace w ON (w.org_id,w.workspace_id)=(s.org_id,s.workspace_id)
    WHERE s.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND s.enabled AND w.archived_at IS NULL
      AND b.revoked_at IS NULL AND v.revoked_at IS NULL AND m.revoked_at IS NULL
      AND NOT EXISTS (
          SELECT FROM public.model_release r WHERE r.route_ref=m.binding_ref
      )
      AND NOT EXISTS (
          SELECT FROM public.space_reference c
          WHERE (c.scope_id,c.resource_id,c.version)=(m.scope_id,m.resource_id,m.version)
      )
$$;
REVOKE ALL ON FUNCTION available_presets() FROM PUBLIC;

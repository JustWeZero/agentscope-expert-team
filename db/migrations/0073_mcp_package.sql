-- The existing package fingerprint covers inputs. Pin the full peer report as well.
CREATE TABLE mcp_package_pin (
    pin_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope_id bigint NOT NULL,
    source_id bigint NOT NULL,
    source_version integer NOT NULL,
    tool nonempty NOT NULL,
    report jsonb NOT NULL,
    variable_id bigint,
    variable_version integer,
    CHECK ((variable_id IS NULL)=(variable_version IS NULL)),
    FOREIGN KEY (scope_id,source_id,source_version)
        REFERENCES capability_tool_source(scope_id,source_id,source_version)
);
CREATE INDEX mcp_package_source ON mcp_package_pin(scope_id,source_id,source_version);
ALTER TABLE mcp_package_pin ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON mcp_package_pin USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_package_pin FOR EACH ROW EXECUTE FUNCTION fixed_fields();

-- The management role has no general read access to encrypted variable grants.
CREATE FUNCTION mcp_package_variable(sid bigint, var text, destination text)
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
      AND m.enabled AND w.archived_at IS NULL AND EXISTS (
        SELECT FROM public.agent_mcp_operations a JOIN public.capability_release r USING(package_id,version)
        WHERE r.scope_id=sid AND r.manifest->>'credential_variable'=var
          AND trim(both '[]' from substring(lower(r.manifest->>'endpoint') from '^https?://(\[[^]]+\]|[^:/]+)'))=destination
    )
$$;
REVOKE ALL ON FUNCTION mcp_package_variable(bigint,text,text) FROM PUBLIC;

CREATE TABLE agent_publication (
    scope_id bigint,
    agent_id bigint,
    version integer CHECK(version>0),
    source_revision integer NOT NULL,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80 AND name=btrim(name)),
    resource_id bigint,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    disabled_at timestamptz,
    PRIMARY KEY(scope_id,agent_id,version),
    UNIQUE(scope_id,agent_id,source_revision),
    FOREIGN KEY(scope_id,agent_id,source_revision)
        REFERENCES agent_draft_revision(scope_id,agent_id,revision),
    FOREIGN KEY(scope_id,resource_id,version)
        REFERENCES resource_version(scope_id,resource_id,version)
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_publication
    FOR EACH ROW EXECUTE FUNCTION fixed_fields('disabled_at');
CREATE FUNCTION guard_agent_disable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.disabled_at IS NOT NULL OR NEW.disabled_at IS NULL THEN
        RAISE EXCEPTION 'agent publication cannot be reactivated' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER disable_once BEFORE UPDATE ON agent_publication
    FOR EACH ROW EXECUTE FUNCTION guard_agent_disable();
ALTER TABLE agent_publication ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON agent_publication USING (
    EXISTS (SELECT FROM agent_draft d WHERE (d.scope_id,d.agent_id)=
        (agent_publication.scope_id,agent_publication.agent_id))
);

-- Each external option corresponds to one immutable, authorized MCP operation.
CREATE VIEW agent_mcp_operations WITH (security_barrier=true) AS
    SELECT t.package_id,t.version,t.name,t.source_id,t.source_version,
           encode(v.content_hash,'hex') AS fingerprint
    FROM capability_tool_source t JOIN capability_package p USING(scope_id,package_id)
    JOIN capability_release r USING(scope_id,package_id,version)
    JOIN resource_version v ON (t.scope_id,t.source_id,t.source_version)=(v.scope_id,v.resource_id,v.version)
    JOIN membership m ON m.scope_id=t.scope_id JOIN workspace w USING(org_id,workspace_id)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND w.archived_at IS NULL AND p.active_version=t.version
      AND p.enabled AND p.removed_at IS NULL AND NOT r.drifted AND v.revoked_at IS NULL;

CREATE VIEW agent_publication_state WITH (security_barrier=true) AS
    SELECT p.scope_id,p.agent_id,p.version,
           p.disabled_at IS NULL AND (
               (d.kind='external' AND p.resource_id IS NULL)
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

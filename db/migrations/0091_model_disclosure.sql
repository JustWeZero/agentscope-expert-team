-- The broker signature cannot recover a deployment preset's public service name.
-- Store that name on the immutable model edition shared by all of its bindings.
CREATE TABLE deployment_model_service (
    scope_id bigint,
    resource_id bigint,
    version integer,
    model_service nonempty NOT NULL,
    PRIMARY KEY (scope_id,resource_id,version),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES resource_version
);
CREATE TRIGGER fixed BEFORE UPDATE ON deployment_model_service FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE VIEW model_disclosure WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,b.mode,l.model_service,
           coalesce(r.provider,s.settings->>'provider') AS provider,
           CASE WHEN x.source_scope IS NULL THEN coalesce(r.model,s.settings->>'model') END AS model,
           pin.tool_refs,
           ARRAY(SELECT n.name::text FROM native_binding n
                 WHERE (n.scope_id,n.resource_id,n.version)=(b.scope_id,b.resource_id,b.version)
                   AND n.revoked_at IS NULL ORDER BY n.name) AS native_tools,
           EXISTS (SELECT FROM preset_tool t
                   WHERE (t.scope_id,t.resource_id,t.version)=(b.scope_id,b.resource_id,b.version)
                     AND t.revoked_at IS NULL) AS has_read_tools
    FROM model_binding b JOIN preset_release p USING(scope_id,resource_id,version)
    JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    LEFT JOIN deployment_model_service l ON (l.scope_id,l.resource_id,l.version)=(m.scope_id,m.resource_id,m.version)
    LEFT JOIN preset_receiver x ON (x.scope_id,x.resource_id,x.version)=(b.scope_id,b.resource_id,b.version)
    LEFT JOIN preset_source d ON (d.source_scope,d.agent_id,d.version)=(x.source_scope,x.agent_id,x.version)
    LEFT JOIN model_release r ON (r.scope_id,r.route_ref)=
        (coalesce(x.source_scope,b.scope_id),coalesce(d.route_ref,m.binding_ref)) AND r.status='published'
    LEFT JOIN space_reference c ON (c.scope_id,c.resource_id,c.version)=(m.scope_id,m.resource_id,m.version)
    LEFT JOIN space_release s ON (s.org_id,s.workspace_id,s.asset_id,s.version)=
        (c.org_id,c.workspace_id,c.asset_id,c.source_version) AND s.route_ref=m.binding_ref AND s.status='published'
    LEFT JOIN capability_expert_pin pin ON (pin.scope_id,pin.expert_id,pin.expert_version)=
        (b.scope_id,b.resource_id,b.version)
    WHERE b.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND p.available;

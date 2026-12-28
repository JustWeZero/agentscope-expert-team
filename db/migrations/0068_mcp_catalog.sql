CREATE TABLE mcp_connection (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    scope_id bigint,
    name nonempty NOT NULL CHECK (name=btrim(name) AND length(name)<=80),
    revision integer NOT NULL DEFAULT 1 CHECK (revision>0),
    draft jsonb NOT NULL CHECK (jsonb_typeof(draft)='object' AND NOT draft ?| ARRAY['token','credential','secret']),
    report jsonb CHECK (jsonb_typeof(report)='object'),
    tried boolean NOT NULL DEFAULT false,
    UNIQUE NULLS NOT DISTINCT (org_id,workspace_id,scope_id,name),
    UNIQUE (id,org_id,workspace_id),
    FOREIGN KEY (org_id,workspace_id) REFERENCES workspace,
    FOREIGN KEY (scope_id,org_id,workspace_id) REFERENCES membership(scope_id,org_id,workspace_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_connection FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('name','revision','draft','report','tried');

CREATE TABLE mcp_publication (
    connection_id bigint,
    version integer CHECK (version>0),
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    scope_id bigint,
    name nonempty NOT NULL,
    draft jsonb NOT NULL,
    report jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    disabled_at timestamptz,
    PRIMARY KEY (connection_id,version),
    FOREIGN KEY (connection_id,org_id,workspace_id) REFERENCES mcp_connection(id,org_id,workspace_id)
);
CREATE TRIGGER fixed BEFORE UPDATE ON mcp_publication FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('disabled_at');
CREATE TRIGGER disable_once BEFORE UPDATE ON mcp_publication FOR EACH ROW
    EXECUTE FUNCTION guard_agent_disable();

CREATE TABLE mcp_receipt (
    scope_id bigint REFERENCES membership,
    key_hash digest256,
    request_hash digest256 NOT NULL,
    response jsonb NOT NULL,
    PRIMARY KEY (scope_id,key_hash)
);
ALTER TABLE mcp_connection ENABLE ROW LEVEL SECURITY;
ALTER TABLE mcp_publication ENABLE ROW LEVEL SECURITY;
ALTER TABLE mcp_receipt ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON mcp_connection USING (
    scope_id IN (SELECT scope_id FROM membership WHERE enabled)
);
CREATE POLICY own ON mcp_publication USING (
    scope_id IN (SELECT scope_id FROM membership WHERE enabled)
) WITH CHECK (
    EXISTS (SELECT FROM mcp_connection c WHERE c.id=connection_id AND c.scope_id=mcp_publication.scope_id)
);
CREATE POLICY own ON mcp_receipt USING (
    scope_id IN (SELECT scope_id FROM membership WHERE enabled)
);
ALTER TABLE management_event DROP CONSTRAINT management_event_operation_check;
ALTER TABLE management_event ADD CHECK (operation IN (
    'preferences.update','prompt.create','prompt.update','prompt.delete',
    'registration.update','registration.invite','model.create','model.verify',
    'model.verified','model.unknown','model.failed','model.publish','model.disable',
    'variable.create','variable.rotate','variable.revoke','variable.delete',
    'space_model.create','space_model.verify','space_model.verified','space_model.unknown',
    'space_model.failed','space_model.publish','space_model.disable','space_model.bind',
    'preset.apply','preset.revoke','preset.restrict','preset.copy',
    'space_agent.create','space_agent.save','space_agent.publish','space_agent.restore',
    'space_agent.disable','space_agent.skill','space_agent.disable_skill','space_agent.trial',
    'mcp.create','mcp.save','mcp.detect','mcp.trial','mcp.publish','mcp.restore',
    'mcp.copy','mcp.disable','mcp.delete'
));

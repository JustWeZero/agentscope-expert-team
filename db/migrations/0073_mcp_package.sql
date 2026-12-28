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

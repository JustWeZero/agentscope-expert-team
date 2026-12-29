CREATE TABLE workspace_upgrade (
    change_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    previous_agent bigint,
    previous_version integer,
    agent_id bigint,
    version integer,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    applied_by name NOT NULL DEFAULT session_user,
    rolled_back_at timestamptz,
    rolled_back_by name,
    FOREIGN KEY (org_id, workspace_id) REFERENCES workspace,
    FOREIGN KEY (org_id, workspace_id, previous_agent, previous_version)
        REFERENCES space_agent_publication,
    FOREIGN KEY (org_id, workspace_id, agent_id, version)
        REFERENCES space_agent_publication,
    CHECK ((previous_agent IS NULL) = (previous_version IS NULL)),
    CHECK ((agent_id IS NULL) = (version IS NULL)),
    CHECK ((rolled_back_at IS NULL) = (rolled_back_by IS NULL))
);
CREATE UNIQUE INDEX workspace_upgrade_current ON workspace_upgrade(org_id, workspace_id)
    WHERE rolled_back_at IS NULL;
REVOKE ALL ON workspace_upgrade FROM PUBLIC;

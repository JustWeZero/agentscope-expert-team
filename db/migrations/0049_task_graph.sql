-- Delegation and prerequisites are different from message delivery.
ALTER TABLE task ADD UNIQUE(scope_id,root_id,revision_no,task_id);
CREATE TABLE task_edge (
    scope_id bigint,
    root_id bigint NOT NULL,
    revision_no integer NOT NULL,
    source_id bigint,
    target_id bigint,
    kind text CHECK (kind IN ('delegate','depends')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(scope_id,source_id,target_id,kind),
    CHECK (source_id<>target_id),
    FOREIGN KEY (scope_id,root_id,revision_no,source_id) REFERENCES task(scope_id,root_id,revision_no,task_id) ON DELETE CASCADE,
    FOREIGN KEY (scope_id,root_id,revision_no,target_id) REFERENCES task(scope_id,root_id,revision_no,task_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX one_delegator ON task_edge(scope_id,target_id) WHERE kind='delegate';
CREATE INDEX edge_root ON task_edge(scope_id,root_id,revision_no);

CREATE TABLE task_role_candidate (
    scope_id bigint,
    task_id bigint,
    resource_id bigint,
    version integer,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(scope_id,task_id,resource_id,version),
    FOREIGN KEY (scope_id,task_id) REFERENCES task ON DELETE CASCADE,
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES resource_version
);

CREATE TABLE task_instance (
    scope_id bigint,
    task_id bigint,
    instance_id bigint NOT NULL,
    PRIMARY KEY(scope_id,task_id),
    FOREIGN KEY (scope_id,task_id) REFERENCES task ON DELETE CASCADE,
    FOREIGN KEY (scope_id,instance_id) REFERENCES chat_instance ON DELETE CASCADE
);

CREATE TABLE graph_stop (
    scope_id bigint,
    key_hash digest256,
    root_id bigint NOT NULL,
    request_hash digest256 NOT NULL,
    stopped bigint[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(scope_id,key_hash),
    FOREIGN KEY(scope_id,root_id) REFERENCES root_task ON DELETE CASCADE
);

DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['task_edge','task_role_candidate','task_instance','graph_stop'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',rel);
        EXECUTE format('CREATE POLICY own ON %I USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled))',rel);
        EXECUTE format('CREATE TRIGGER fixed BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION fixed_fields()',rel);
    END LOOP;
END $$;

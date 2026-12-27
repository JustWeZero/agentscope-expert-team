-- A restriction belongs to the goal (including revisions and retries).
CREATE TABLE read_only_goal (
    scope_id bigint,
    root_id bigint,
    PRIMARY KEY(scope_id,root_id),
    FOREIGN KEY(scope_id,root_id) REFERENCES root_task ON DELETE CASCADE
);
ALTER TABLE agent_trial_plan ADD COLUMN read_only boolean NOT NULL DEFAULT false;

CREATE FUNCTION inherit_read_only_goal() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    INSERT INTO public.read_only_goal(scope_id,root_id)
        SELECT scope_id,NEW.child_root_id FROM public.read_only_goal
        WHERE (scope_id,root_id)=(NEW.scope_id,NEW.root_id)
        ON CONFLICT DO NOTHING;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION inherit_read_only_goal() FROM PUBLIC;
CREATE TRIGGER inherit_read_only_goal AFTER UPDATE OF child_root_id ON instance_input
    FOR EACH ROW WHEN (OLD.child_root_id IS NULL AND NEW.child_root_id IS NOT NULL)
    EXECUTE FUNCTION inherit_read_only_goal();

-- Only an authorized dispatch may narrow a child's capabilities. NULL inherits
-- the parent's ceiling, whereas an empty array allows no tool calls.
CREATE TABLE delegated_tools (
    scope_id bigint,
    target_id bigint,
    source_id bigint NOT NULL,
    kind text NOT NULL DEFAULT 'delegate' CHECK (kind='delegate'),
    step_key nonempty NOT NULL,
    candidate jsonb NOT NULL CHECK (jsonb_typeof(candidate)='object'),
    read_only boolean NOT NULL,
    allowed_tools text[],
    instruction text CHECK (length(btrim(instruction)) BETWEEN 1 AND 32000),
    PRIMARY KEY(scope_id,target_id),
    FOREIGN KEY(scope_id,source_id,target_id,kind)
        REFERENCES task_edge(scope_id,source_id,target_id,kind) ON DELETE CASCADE
);
DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['read_only_goal','delegated_tools'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',rel);
        EXECUTE format('CREATE POLICY own ON %I USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled))',rel);
        EXECUTE format('CREATE TRIGGER fixed BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION fixed_fields()',rel);
    END LOOP;
END $$;

-- A delegated task requires both its own matching instance and the step receipt.
-- Keep live identity, membership and revocation checks in the runner's scope.
CREATE VIEW task_tool_policy WITH (security_barrier=true) AS
    SELECT t.scope_id,t.task_id,t.attempt_no,t.root_id,t.revision_no,t.resource_id,t.version,
           m.org_id,m.workspace_id,m.principal_id,e.source_id,
           (g.root_id IS NOT NULL OR coalesce(d.read_only,false)) AS read_only,d.allowed_tools,
           (e.source_id IS NULL OR (d.target_id IS NOT NULL AND i.instance_id IS NOT NULL)) AS admitted,
           CASE WHEN x.agent_id IS NOT NULL THEN 'shared'
                WHEN p.agent_id IS NOT NULL THEN 'personal' ELSE 'preset' END AS origin,
           coalesce(x.agent_id,p.agent_id,t.resource_id) AS candidate_id,
           i.instance_id
    FROM task t JOIN membership m USING(scope_id)
    JOIN workspace w USING(org_id,workspace_id)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN resource_version v USING(scope_id,resource_id,version)
    LEFT JOIN read_only_goal g USING(scope_id,root_id)
    LEFT JOIN task_edge e ON (e.scope_id,e.target_id,e.kind)=(t.scope_id,t.task_id,'delegate')
    LEFT JOIN delegated_tools d ON (d.scope_id,d.target_id)=(e.scope_id,e.target_id)
    LEFT JOIN task_instance a ON (a.scope_id,a.task_id)=(t.scope_id,t.task_id)
    LEFT JOIN chat_instance i ON (i.scope_id,i.instance_id,i.conversation_id,i.resource_id,i.version)=
        (t.scope_id,a.instance_id,r.conversation_id,t.resource_id,t.version)
        AND i.instance_id IS DISTINCT FROM r.instance_id
    LEFT JOIN space_agent_reference x ON (x.scope_id,x.resource_id,x.version)=(t.scope_id,t.resource_id,t.version)
    LEFT JOIN agent_publication p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND w.archived_at IS NULL AND v.revoked_at IS NULL AND p.disabled_at IS NULL;

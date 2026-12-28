-- A single external tool is the whole candidate grant. Never interpret a service description as a grant.
CREATE OR REPLACE VIEW supervisor_candidates WITH (security_barrier=true) AS
    SELECT p.scope_id,p.task_id,p.resource_id,p.version,c.name,c.kind,c.origin,
           coalesce(c.agent_id,c.resource_id) AS agent_id,
           CASE WHEN c.kind='external' THEN
               jsonb_build_array(jsonb_build_object('name',c.content#>>'{connection,tool}'))
           ELSE coalesce(c.content->'tools',c.builtins,'[]'::jsonb) END AS tools
    FROM task_role_candidate p JOIN chat_target c USING(scope_id,resource_id,version)
    WHERE p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

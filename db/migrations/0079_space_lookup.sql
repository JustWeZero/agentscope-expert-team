-- Keep one row per publication. Only external versions look up a connection.
CREATE OR REPLACE VIEW space_direct_state AS
    SELECT p.org_id,p.workspace_id,p.agent_id,p.version,d.kind,p.disabled_at,
           p.disabled_at IS NULL AND CASE WHEN d.kind='external' THEN EXISTS (
               SELECT FROM space_agent_revision r
               JOIN mcp_publication z ON (z.org_id,z.workspace_id,z.connection_id,z.version)=
                   (r.org_id,r.workspace_id,(r.content->'connection'->>'id')::bigint,
                    (r.content->'connection'->>'version')::integer)
               JOIN mcp_credential c ON (c.org_id,c.workspace_id,c.credential_id,c.version)=
                   (z.org_id,z.workspace_id,(z.draft->>'credential_id')::bigint,(z.draft->>'credential_version')::integer)
               WHERE (r.agent_id,r.revision)=(p.agent_id,p.source_revision)
                 AND z.scope_id IS NULL AND c.owner_id IS NULL
                 AND z.disabled_at IS NULL AND c.revoked_at IS NULL
           ) ELSE m.status='published' AND NOT EXISTS (
               SELECT FROM space_agent_skill a JOIN space_skill k ON
                  (k.org_id,k.workspace_id,k.package_id,k.version)=(a.org_id,a.workspace_id,a.package_id,a.skill_version)
               WHERE (a.org_id,a.workspace_id,a.agent_id,a.version)=(p.org_id,p.workspace_id,p.agent_id,p.version)
                 AND k.disabled_at IS NOT NULL
           ) END AS available
    FROM space_agent_publication p JOIN space_agent d USING(org_id,workspace_id,agent_id)
    LEFT JOIN space_release m ON (m.org_id,m.workspace_id,m.id,m.version)=(p.org_id,p.workspace_id,p.model_id,p.model_version);

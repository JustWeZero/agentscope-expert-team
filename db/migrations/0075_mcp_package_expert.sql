CREATE OR REPLACE FUNCTION bind_mcp_expert(sid bigint, draft bigint, ver integer, trial bigint)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE doc jsonb; ref jsonb; rid bigint; run_mode text; head integer;
BEGIN
    SELECT r.content,d.revision INTO STRICT doc,head
        FROM public.agent_draft d JOIN public.agent_draft_revision r USING(scope_id,agent_id,revision)
        WHERE (d.scope_id,d.agent_id)=(sid,draft) AND d.kind='external'
          AND sid=nullif(current_setting('app.scope_id',true),'')::bigint FOR UPDATE OF d;
    IF trial IS NOT NULL THEN
        SELECT mode INTO STRICT run_mode FROM public.agent_trial
            WHERE (scope_id,trial_id,agent_id,draft_revision)=(sid,trial,draft,head)
              AND trial=nullif(current_setting('app.trial_id',true),'')::bigint AND ver=1;
    ELSE
        SELECT p.resource_id INTO rid FROM public.agent_publication p
            WHERE (p.scope_id,p.agent_id)=(sid,draft) ORDER BY version DESC LIMIT 1;
    END IF;
    ref := doc->'connection';
    IF ref->>'origin'='package' THEN
        PERFORM FROM public.mcp_package_pin i JOIN public.agent_mcp_operations a USING(source_id,source_version)
            WHERE (i.scope_id,i.pin_id,i.source_version)=(sid,(ref->>'id')::bigint,(ref->>'version')::integer)
              AND i.tool=ref->>'tool' AND i.tool=a.name
              AND i.report->'tools'->i.tool->>'fingerprint'=ref->>'fingerprint'
              AND i.report->'tools'->i.tool->>'read_only'='true';
    ELSE
        PERFORM FROM public.mcp_publication p
            WHERE (p.connection_id,p.version)=((ref->>'id')::bigint,(ref->>'version')::integer)
              AND ref->>'origin'='personal' AND p.scope_id=sid
              AND p.report->'tools'->(ref->>'tool')->>'fingerprint'=ref->>'fingerprint'
              AND EXISTS (SELECT FROM jsonb_array_elements(p.draft->'capabilities') c WHERE c->>'tool'=ref->>'tool')
              AND public.lock_mcp_publication(p.connection_id,p.version);
    END IF;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    IF rid IS NULL THEN
        INSERT INTO public.resource(scope_id,kind,name,trial_id)
            VALUES(sid,'agent','mcp/'||gen_random_uuid(),trial) RETURNING resource_id INTO rid;
    END IF;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,rid,ver,sha256(convert_to(doc::text,'UTF8')),gen_random_uuid());
    INSERT INTO public.mcp_expert VALUES(sid,rid,ver,doc->>'name',ref,trial,coalesce(run_mode='simulate',false));
    RETURN rid;
END $$;
REVOKE ALL ON FUNCTION bind_mcp_expert(bigint,bigint,integer,bigint) FROM PUBLIC;

CREATE OR REPLACE VIEW mcp_release WITH (security_barrier=true) AS
    SELECT x.scope_id,x.resource_id,x.version,x.name,
        (v.revoked_at IS NULL AND p.disabled_at IS NULL AND c.revoked_at IS NULL
         AND (x.trial_id IS NOT NULL OR (a.agent_id IS NOT NULL AND a.disabled_at IS NULL))) AS available
    FROM mcp_expert x JOIN resource_version v USING(scope_id,resource_id,version)
    JOIN membership m USING(scope_id) JOIN workspace w USING(org_id,workspace_id)
    JOIN mcp_publication p ON (p.connection_id,p.version)=((x.ref->>'id')::bigint,(x.ref->>'version')::integer)
    JOIN mcp_credential c ON (c.credential_id,c.version)=
        ((p.draft->>'credential_id')::bigint,(p.draft->>'credential_version')::integer)
    LEFT JOIN agent_publication a ON (a.scope_id,a.resource_id,a.version)=(x.scope_id,x.resource_id,x.version)
    WHERE trial_domain(x.trial_id) AND x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND x.ref->>'origin'='personal' AND p.scope_id=x.scope_id AND m.enabled AND w.archived_at IS NULL
    UNION ALL
    SELECT x.scope_id,x.resource_id,x.version,x.name,
        (v.revoked_at IS NULL AND src.source_id IS NOT NULL
         AND (x.trial_id IS NOT NULL OR (a.agent_id IS NOT NULL AND a.disabled_at IS NULL))) AS available
    FROM mcp_expert x JOIN resource_version v USING(scope_id,resource_id,version)
    JOIN mcp_package_pin i ON (i.scope_id,i.pin_id,i.source_version)=
        (x.scope_id,(x.ref->>'id')::bigint,(x.ref->>'version')::integer)
    LEFT JOIN agent_mcp_operations src ON (src.source_id,src.source_version)=(i.source_id,i.source_version)
    LEFT JOIN agent_publication a ON (a.scope_id,a.resource_id,a.version)=(x.scope_id,x.resource_id,x.version)
    WHERE x.ref->>'origin'='package' AND trial_domain(x.trial_id)
      AND x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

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
    'mcp.copy','mcp.disable','mcp.delete','mcp.map'
));

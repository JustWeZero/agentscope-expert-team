CREATE TABLE agent_binding (
    scope_id bigint,
    resource_id bigint,
    version integer,
    agent_id bigint NOT NULL,
    revision integer NOT NULL,
    native_refs jsonb NOT NULL CHECK (jsonb_typeof(native_refs)='object'),
    PRIMARY KEY (scope_id,resource_id,version),
    UNIQUE (scope_id,agent_id,version),
    UNIQUE (scope_id,agent_id,revision),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES model_binding,
    FOREIGN KEY (scope_id,agent_id,revision) REFERENCES agent_draft_revision
);
ALTER TABLE agent_binding ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON agent_binding USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_binding FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE FUNCTION freeze_agent_binding(
    sid bigint, draft bigint, release integer, doc jsonb, signature bytea, builtins jsonb
) RETURNS TABLE (expert_id bigint, expert_ref uuid, route_id bigint, route_version integer, digest bytea)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    head integer;
    source text := doc->'model'->>'origin';
    source_id bigint := (doc->'model'->>'id')::bigint;
    source_version integer := (doc->'model'->>'version')::integer;
    mode_name text := 'live';
    target uuid;
    window_size integer;
    tool_id bigint;
    tool_version integer;
    tool_name text;
    tool_hash bytea;
    remote jsonb;
    item jsonb;
BEGIN
    SELECT d.revision INTO STRICT head
    FROM public.agent_draft d JOIN public.agent_draft_revision r USING(scope_id,agent_id,revision)
    JOIN public.membership m USING(scope_id) JOIN public.workspace w USING(org_id,workspace_id)
    WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND (d.scope_id,d.agent_id)=(sid,draft) AND d.kind IN ('native','supervisor')
      AND m.enabled AND w.archived_at IS NULL AND r.content=doc
    FOR UPDATE OF d;
    IF source='personal' THEN
        SELECT r.route_ref,r.context_limit INTO STRICT target,window_size
        FROM public.model_release r JOIN public.membership m USING(scope_id)
        JOIN public.workspace w USING(org_id,workspace_id)
        WHERE (r.scope_id,r.id,r.version)=(sid,source_id,source_version) AND r.status='published'
          AND w.kind='personal' AND w.personal_owner=m.principal_id FOR SHARE OF r;
        INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'model','personal:'||target)
            ON CONFLICT DO NOTHING;
        SELECT resource_id INTO STRICT route_id FROM public.resource
            WHERE (scope_id,kind,name)=(sid,'model','personal:'||target) FOR UPDATE;
        route_version := 1;
        INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
            VALUES (sid,route_id,route_version,signature,target) ON CONFLICT DO NOTHING;
    ELSIF source='shared' THEN
        SELECT r.route_ref,(r.settings->>'context_limit')::integer INTO STRICT target,window_size
        FROM public.space_release r
        WHERE (r.id,r.version)=(source_id,source_version) AND r.status='published'
          AND public.in_space(r.org_id,r.workspace_id,false) FOR SHARE OF r;
        route_id := public.copy_space_model(source_id,signature);
        route_version := 1;
    ELSIF source='preset' THEN
        SELECT p.model_id,p.model_version,p.mode,p.context_limit,v.content_hash,v.binding_ref
            INTO STRICT route_id,route_version,mode_name,window_size,signature,target
        FROM public.available_presets() p
        JOIN public.model_binding b ON (b.scope_id,b.resource_id,b.version)=(sid,p.agent_id,p.agent_version)
        JOIN public.resource_version v ON (v.scope_id,v.resource_id,v.version)=(sid,p.model_id,p.model_version)
        WHERE (p.model_id,p.model_version)=(source_id,source_version) AND b.revoked_at IS NULL
        ORDER BY p.agent_id,p.agent_version LIMIT 1 FOR SHARE OF b,v;
    ELSE
        RAISE NO_DATA_FOUND;
    END IF;
    PERFORM FROM public.resource_version v
        WHERE (v.scope_id,v.resource_id,v.version,v.content_hash,v.binding_ref)
              =(sid,route_id,route_version,signature,target) AND v.revoked_at IS NULL FOR SHARE OF v;
    IF NOT FOUND OR (window_size IS NULL AND
        (jsonb_array_length(doc->'tools')>0 OR jsonb_array_length(doc->'skills')>0)) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    SELECT coalesce(jsonb_agg(t ORDER BY n),'[]'::jsonb) INTO remote
        FROM jsonb_array_elements(doc->'tools') WITH ORDINALITY AS x(t,n) WHERE t ? 'package_id';
    FOR item IN SELECT value FROM jsonb_array_elements(remote || (doc->'skills')) LOOP
        PERFORM FROM public.capability_package p
        JOIN public.capability_release r USING(scope_id,package_id)
        WHERE (p.scope_id,p.package_id,p.active_version)=(sid,(item->>'package_id')::bigint,(item->>'version')::integer)
          AND p.enabled AND p.removed_at IS NULL AND r.version=p.active_version AND NOT r.drifted
        FOR SHARE OF p,r;
        IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    END LOOP;
    FOR item IN SELECT value FROM jsonb_array_elements(remote) LOOP
        PERFORM FROM public.capability_tool_source s
        JOIN public.resource_version v ON (v.scope_id,v.resource_id,v.version)=(s.scope_id,s.source_id,s.source_version)
        WHERE (s.scope_id,s.package_id,s.version,s.name)=(sid,(item->>'package_id')::bigint,
             (item->>'version')::integer,item->>'name')
          AND v.revoked_at IS NULL AND encode(v.content_hash,'hex')=item->>'fingerprint' FOR SHARE OF v;
        IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    END LOOP;

    SELECT a.resource_id INTO expert_id FROM public.agent_binding a
        WHERE (a.scope_id,a.agent_id)=(sid,draft) ORDER BY a.version DESC LIMIT 1;
    IF NOT FOUND THEN
        INSERT INTO public.resource(scope_id,kind,name) VALUES (sid,'agent','catalog/'||gen_random_uuid())
            RETURNING resource_id INTO expert_id;
    END IF;
    expert_ref := gen_random_uuid();
    digest := sha256(convert_to(doc::text,'UTF8'));
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,expert_id,release,sha256(digest||signature),expert_ref);
    INSERT INTO public.model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
        VALUES(sid,expert_id,release,expert_ref,route_id,route_version,mode_name,window_size);
    INSERT INTO public.agent_binding VALUES(sid,expert_id,release,draft,head,builtins);
    INSERT INTO public.capability_expert_pin VALUES(sid,expert_id,release,remote,doc->'skills');
    FOR tool_name,tool_hash IN SELECT key,decode(value,'hex') FROM jsonb_each_text(builtins) ORDER BY key LOOP
        INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'tool','native:'||tool_name)
            ON CONFLICT DO NOTHING;
        SELECT resource_id INTO STRICT tool_id FROM public.resource
            WHERE (scope_id,kind,name)=(sid,'tool','native:'||tool_name) FOR UPDATE;
        SELECT version INTO tool_version FROM public.resource_version
            WHERE (scope_id,resource_id)=(sid,tool_id) AND content_hash=tool_hash AND revoked_at IS NULL
            ORDER BY version DESC LIMIT 1 FOR SHARE;
        IF NOT FOUND THEN
            SELECT coalesce(max(version),0)+1 INTO tool_version FROM public.resource_version
                WHERE (scope_id,resource_id)=(sid,tool_id);
            INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
                VALUES(sid,tool_id,tool_version,tool_hash,gen_random_uuid());
        END IF;
        INSERT INTO public.native_binding(scope_id,resource_id,version,name,tool_id,tool_version)
            VALUES(sid,expert_id,release,tool_name,tool_id,tool_version);
    END LOOP;
    RETURN NEXT;
END $$;
REVOKE ALL ON FUNCTION freeze_agent_binding(bigint,bigint,integer,jsonb,bytea,jsonb) FROM PUBLIC;

CREATE FUNCTION disable_agent_binding(sid bigint, rid bigint, ver integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    UPDATE public.model_binding b SET revoked_at=clock_timestamp()
    FROM public.agent_binding a
    WHERE (b.scope_id,b.resource_id,b.version)=(a.scope_id,a.resource_id,a.version)
      AND (a.scope_id,a.resource_id,a.version)=(sid,rid,ver)
      AND a.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND b.revoked_at IS NULL
      AND EXISTS (SELECT FROM public.membership m JOIN public.workspace w USING(org_id,workspace_id)
                  WHERE m.scope_id=sid AND m.enabled AND w.archived_at IS NULL);
    IF NOT FOUND THEN RETURN false; END IF;
    UPDATE public.resource_version SET revoked_at=clock_timestamp()
      WHERE (scope_id,resource_id,version)=(sid,rid,ver) AND revoked_at IS NULL;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION disable_agent_binding(bigint,bigint,integer) FROM PUBLIC;

CREATE VIEW frozen_agent WITH (security_barrier=true) AS
    SELECT a.scope_id,a.resource_id,a.version,d.kind,r.name,r.content::text AS definition,a.native_refs,
        (r.content->'model'->>'origin'<>'preset' OR EXISTS (
            SELECT FROM model_binding p
            JOIN resource_version pv USING(scope_id,resource_id,version,binding_ref)
            WHERE (p.scope_id,p.model_id,p.model_version)=(b.scope_id,b.model_id,b.model_version)
              AND p.revoked_at IS NULL AND pv.revoked_at IS NULL
              AND NOT EXISTS (SELECT FROM agent_binding z WHERE
                (z.scope_id,z.resource_id,z.version)=(p.scope_id,p.resource_id,p.version))
        ))
        AND NOT EXISTS (
            SELECT FROM jsonb_each_text(a.native_refs) n
            WHERE NOT EXISTS (
                SELECT FROM native_binding x JOIN resource_version v
                    ON (v.scope_id,v.resource_id,v.version)=(x.scope_id,x.tool_id,x.tool_version)
                WHERE (x.scope_id,x.resource_id,x.version,x.name)=(a.scope_id,a.resource_id,a.version,n.key)
                  AND x.revoked_at IS NULL AND v.revoked_at IS NULL AND encode(v.content_hash,'hex')=n.value
            )
        )
        AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(pin.tool_refs || pin.skill_refs) i
            WHERE NOT EXISTS (
                SELECT FROM capability_package p JOIN capability_release c USING(scope_id,package_id)
                WHERE (c.scope_id,c.package_id,c.version)=(a.scope_id,(i->>'package_id')::bigint,(i->>'version')::integer)
                  AND p.enabled AND p.removed_at IS NULL AND p.active_version=c.version AND NOT c.drifted
            )
        )
        AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(pin.tool_refs) i
            WHERE NOT EXISTS (
                SELECT FROM capability_tool_source s JOIN resource_version v
                  ON (v.scope_id,v.resource_id,v.version)=(s.scope_id,s.source_id,s.source_version)
                WHERE (s.scope_id,s.package_id,s.version,s.name)=(a.scope_id,(i->>'package_id')::bigint,
                       (i->>'version')::integer,i->>'name')
                  AND v.revoked_at IS NULL AND encode(v.content_hash,'hex')=i->>'fingerprint'
            )
        ) AS available
    FROM agent_binding a JOIN agent_draft d USING(scope_id,agent_id)
    JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=(a.scope_id,a.agent_id,a.revision)
    JOIN model_binding b ON (b.scope_id,b.resource_id,b.version)=(a.scope_id,a.resource_id,a.version)
    JOIN capability_expert_pin pin ON (pin.scope_id,pin.expert_id,pin.expert_version)=(a.scope_id,a.resource_id,a.version)
    JOIN membership m ON m.scope_id=a.scope_id
    JOIN workspace w ON (w.org_id,w.workspace_id)=(m.org_id,m.workspace_id)
    WHERE a.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND w.archived_at IS NULL;

CREATE OR REPLACE VIEW preset_release WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,coalesce(f.name,a.name)::nonempty AS name,
           b.revoked_at IS NULL AND v.revoked_at IS NULL AND m.revoked_at IS NULL
              AND coalesce(f.available,true) AS available
    FROM model_binding b
    JOIN membership u USING(scope_id)
    JOIN resource a USING(scope_id,resource_id)
    JOIN resource_version v USING(scope_id,resource_id,version,binding_ref)
    JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    LEFT JOIN frozen_agent f ON (f.scope_id,f.resource_id,f.version)=(b.scope_id,b.resource_id,b.version)
    WHERE u.enabled AND a.kind='agent' AND f.kind IS DISTINCT FROM 'supervisor'
      AND b.scope_id=nullif(current_setting('app.scope_id', true),'')::bigint;

CREATE OR REPLACE FUNCTION available_presets() RETURNS TABLE(
    agent_id bigint, agent_version integer, name text, model_id bigint,
    model_version integer, context_limit integer, mode text
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT b.resource_id,b.version,a.name::text,b.model_id,b.model_version,b.context_limit,b.mode
    FROM public.model_binding b
    JOIN public.resource a ON (a.scope_id,a.resource_id)=(b.scope_id,b.resource_id) AND a.kind='agent'
    JOIN public.resource_version v ON (v.scope_id,v.resource_id,v.version)=(b.scope_id,b.resource_id,b.version)
    JOIN public.resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN public.membership s ON s.scope_id=b.scope_id
    JOIN public.workspace w ON (w.org_id,w.workspace_id)=(s.org_id,s.workspace_id)
    WHERE s.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND s.enabled AND w.archived_at IS NULL
      AND b.revoked_at IS NULL AND v.revoked_at IS NULL AND m.revoked_at IS NULL
      AND NOT EXISTS (
          SELECT FROM public.model_release r WHERE r.route_ref=m.binding_ref
      )
      AND NOT EXISTS (
          SELECT FROM public.space_reference c
          WHERE (c.scope_id,c.resource_id,c.version)=(m.scope_id,m.resource_id,m.version)
      )
      AND NOT EXISTS (
          SELECT FROM public.agent_binding c
          WHERE (c.scope_id,c.resource_id,c.version)=(b.scope_id,b.resource_id,b.version)
      )
$$;

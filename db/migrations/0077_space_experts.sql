ALTER TABLE space_agent DROP CONSTRAINT space_agent_kind_check,
    ADD CHECK (kind IN ('native','external','supervisor'));
ALTER TABLE space_agent_revision DROP CONSTRAINT space_agent_revision_content_check,
    ADD CHECK (jsonb_typeof(content)='object'
        AND content->>'name' IS NOT NULL AND (content->>'connection' IS NULL OR content->'connection' @> '{"origin":"shared"}')
        AND (content->>'model' IS NULL OR content->'model'->>'origin'='shared')
        AND NOT jsonb_path_exists(content,'$.tools[*] ? (exists(@.package_id))')
        AND NOT jsonb_path_exists(content,'$.candidates[*] ? (@.origin != "shared" || @.version == null)'));
ALTER TABLE space_agent_publication ALTER model_id DROP NOT NULL, ALTER model_version DROP NOT NULL,
    ADD CHECK ((model_id IS NULL)=(model_version IS NULL));
ALTER TABLE space_agent_reference DROP CONSTRAINT space_agent_reference_scope_id_resource_id_version_fkey,
    ADD FOREIGN KEY(scope_id,resource_id,version) REFERENCES resource_version;

CREATE FUNCTION check_space_source() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE typ text; ref jsonb;
BEGIN
    SELECT d.kind,r.content->'connection' INTO STRICT typ,ref
    FROM public.space_agent d JOIN public.space_agent_revision r USING(org_id,workspace_id,agent_id)
    WHERE (d.agent_id,r.revision)=(NEW.agent_id,NEW.source_revision);
    IF (typ='external')<>(NEW.model_id IS NULL) THEN RAISE check_violation; END IF;
    IF typ='external' THEN
        PERFORM FROM public.mcp_publication p
        WHERE (p.org_id,p.workspace_id,p.connection_id,p.version)=
            (NEW.org_id,NEW.workspace_id,(ref->>'id')::bigint,(ref->>'version')::integer)
          AND ref->>'origin'='shared' AND p.scope_id IS NULL
          AND p.report->'tools'->(ref->>'tool')->>'fingerprint'=ref->>'fingerprint'
          AND EXISTS (SELECT FROM jsonb_array_elements(p.draft->'capabilities') c WHERE c->>'tool'=ref->>'tool')
          AND public.lock_mcp_publication(p.connection_id,p.version);
        IF NOT FOUND THEN RAISE check_violation; END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER source BEFORE INSERT ON space_agent_publication FOR EACH ROW EXECUTE FUNCTION check_space_source();

CREATE OR REPLACE VIEW space_direct_state AS
    SELECT p.org_id,p.workspace_id,p.agent_id,p.version,d.kind,p.disabled_at,
           p.disabled_at IS NULL AND m.status='published' AND NOT EXISTS (
               SELECT FROM space_agent_skill a JOIN space_skill k ON
                  (k.org_id,k.workspace_id,k.package_id,k.version)=(a.org_id,a.workspace_id,a.package_id,a.skill_version)
               WHERE (a.org_id,a.workspace_id,a.agent_id,a.version)=(p.org_id,p.workspace_id,p.agent_id,p.version)
                 AND k.disabled_at IS NOT NULL
           ) AS available
    FROM space_agent_publication p JOIN space_agent d USING(org_id,workspace_id,agent_id)
    JOIN space_release m ON (m.org_id,m.workspace_id,m.id,m.version)=(p.org_id,p.workspace_id,p.model_id,p.model_version)
    UNION ALL
    SELECT p.org_id,p.workspace_id,p.agent_id,p.version,d.kind,p.disabled_at,
           p.disabled_at IS NULL AND z.disabled_at IS NULL AND c.revoked_at IS NULL
    FROM space_agent_publication p JOIN space_agent d USING(org_id,workspace_id,agent_id)
    JOIN space_agent_revision r ON (r.agent_id,r.revision)=(p.agent_id,p.source_revision)
    JOIN mcp_publication z ON (z.org_id,z.workspace_id,z.connection_id,z.version)=
        (p.org_id,p.workspace_id,(r.content->'connection'->>'id')::bigint,
         (r.content->'connection'->>'version')::integer)
    JOIN mcp_credential c ON (c.org_id,c.workspace_id,c.credential_id,c.version)=
        (z.org_id,z.workspace_id,(z.draft->>'credential_id')::bigint,(z.draft->>'credential_version')::integer)
    WHERE d.kind='external' AND z.scope_id IS NULL AND c.owner_id IS NULL;
CREATE OR REPLACE VIEW space_agent_state AS
    SELECT p.org_id,p.workspace_id,p.agent_id,p.version,p.kind,p.disabled_at,
           p.available AND NOT EXISTS (
               SELECT FROM space_candidate c JOIN space_direct_state k ON
                 (k.org_id,k.workspace_id,k.agent_id,k.version)=(c.org_id,c.workspace_id,c.candidate_id,c.candidate_version)
               WHERE (c.org_id,c.workspace_id,c.agent_id,c.version)=(p.org_id,p.workspace_id,p.agent_id,p.version)
                 AND (k.kind NOT IN ('native','external') OR NOT k.available)
           ) AS available
    FROM space_direct_state p;

CREATE FUNCTION bind_space_mcp(k bigint,v integer) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    p public.space_agent_publication;
    doc jsonb;
    rid bigint;
BEGIN
    SELECT a.* INTO STRICT p FROM public.space_agent_publication a
    WHERE (a.agent_id,a.version)=(k,v) AND a.disabled_at IS NULL
      AND public.in_space(a.org_id,a.workspace_id,false) FOR SHARE OF a;
    PERFORM pg_advisory_xact_lock(hashtextextended('space-agent:'||sid||':'||k,0));
    SELECT resource_id INTO rid FROM public.space_agent_reference
        WHERE (scope_id,agent_id,version)=(sid,k,v);
    IF FOUND THEN RETURN rid; END IF;
    SELECT r.content INTO STRICT doc FROM public.space_agent_revision r
    JOIN public.space_agent_state s USING(org_id,workspace_id,agent_id)
    WHERE (s.agent_id,s.version,r.revision)=(k,v,p.source_revision) AND s.kind='external'
      AND s.available AND public.lock_mcp_publication((r.content->'connection'->>'id')::bigint,
          (r.content->'connection'->>'version')::integer);
    INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'agent','catalog/workspace/'||k) ON CONFLICT DO NOTHING;
    SELECT resource_id INTO STRICT rid FROM public.resource
        WHERE (scope_id,kind,name)=(sid,'agent','catalog/workspace/'||k) FOR UPDATE;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,rid,v,sha256(convert_to(doc::text,'UTF8')),gen_random_uuid());
    INSERT INTO public.mcp_expert VALUES(sid,rid,v,doc->>'name',doc->'connection',NULL,false);
    INSERT INTO public.space_agent_reference VALUES(sid,p.org_id,p.workspace_id,k,v,rid);
    RETURN rid;
END $$;
REVOKE ALL ON FUNCTION bind_space_mcp(bigint,integer) FROM PUBLIC;

CREATE OR REPLACE FUNCTION prepare_space_trial(k bigint,rev integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    doc jsonb; typ text;
BEGIN
    SELECT r.content,d.kind INTO doc,typ FROM public.space_agent d JOIN public.space_agent_revision r
        USING(org_id,workspace_id,agent_id,revision)
        WHERE (d.agent_id,d.revision)=(k,rev) AND d.kind IN ('native','external','supervisor')
          AND public.in_space(d.org_id,d.workspace_id,true) FOR SHARE OF d;
    IF NOT FOUND THEN RETURN false; END IF;
    INSERT INTO public.agent_draft(scope_id,agent_id,kind,revision,create_key,create_hash,space_trial)
        OVERRIDING SYSTEM VALUE VALUES(sid,k,typ,rev,sha256(convert_to('space-trial:'||k,'UTF8')),
            sha256(convert_to(doc::text,'UTF8')),true)
        ON CONFLICT(scope_id,agent_id) DO UPDATE SET revision=excluded.revision
        WHERE agent_draft.space_trial AND agent_draft.revision<excluded.revision;
    INSERT INTO public.agent_draft_revision(scope_id,agent_id,revision,name,content)
        VALUES(sid,k,rev,doc->>'name',doc) ON CONFLICT DO NOTHING;
    RETURN true;
END $$;

CREATE OR REPLACE VIEW frozen_agent WITH (security_barrier=true) AS
    SELECT f.scope_id,f.resource_id,f.version,f.kind,f.name,f.definition,f.native_refs,
        f.available AND (NOT d.space_trial OR in_space(m.org_id,m.workspace_id,true)) AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(f.definition::jsonb->'candidates') i
            WHERE i->>'origin'='shared' AND NOT EXISTS (
                SELECT FROM space_direct_state s WHERE
                   (s.org_id,s.workspace_id,s.agent_id,s.version)=(m.org_id,m.workspace_id,
                     (i->>'id')::bigint,(i->>'version')::integer) AND s.kind IN ('native','external') AND s.available
            )
        ) AS available
    FROM personal_frozen_agent f JOIN membership m USING(scope_id)
    JOIN agent_binding b USING(scope_id,resource_id,version)
    JOIN agent_draft d ON (d.scope_id,d.agent_id)=(b.scope_id,b.agent_id)
    UNION ALL
    SELECT x.scope_id,x.resource_id,x.version,s.kind,r.content->>'name',r.content::text,p.native_refs,
        s.available AND NOT EXISTS (
            SELECT FROM jsonb_each_text(p.native_refs) n WHERE NOT EXISTS (
                SELECT FROM native_binding t JOIN resource_version v
                   ON (v.scope_id,v.resource_id,v.version)=(t.scope_id,t.tool_id,t.tool_version)
                WHERE (t.scope_id,t.resource_id,t.version,t.name)=(x.scope_id,x.resource_id,x.version,n.key)
                  AND t.revoked_at IS NULL AND v.revoked_at IS NULL AND encode(v.content_hash,'hex')=n.value
            )
        ) AS available
    FROM space_agent_reference x JOIN space_agent_publication p USING(org_id,workspace_id,agent_id,version)
    JOIN space_agent_state s USING(org_id,workspace_id,agent_id,version)
    JOIN space_agent_revision r ON (r.org_id,r.workspace_id,r.agent_id,r.revision)=
        (p.org_id,p.workspace_id,p.agent_id,p.source_revision)
    WHERE x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND in_space(x.org_id,x.workspace_id,false);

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
              AND ((ref->>'origin'='personal' AND p.scope_id=sid)
                   OR (ref->>'origin'='shared' AND p.scope_id IS NULL))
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
         AND ((x.trial_id IS NOT NULL AND NOT EXISTS (
              SELECT FROM agent_trial t JOIN agent_draft d USING(scope_id,agent_id)
              WHERE (t.scope_id,t.trial_id)=(x.scope_id,x.trial_id) AND d.space_trial AND NOT m.is_admin))
              OR EXISTS (SELECT FROM space_agent_reference y JOIN space_agent_state s USING(org_id,workspace_id,agent_id,version)
                  WHERE (y.scope_id,y.resource_id,y.version)=(x.scope_id,x.resource_id,x.version) AND s.available)
              OR (a.agent_id IS NOT NULL AND a.disabled_at IS NULL))) AS available
    FROM mcp_expert x JOIN resource_version v USING(scope_id,resource_id,version)
    JOIN membership m USING(scope_id) JOIN workspace w USING(org_id,workspace_id)
    JOIN mcp_publication p ON (p.connection_id,p.version)=((x.ref->>'id')::bigint,(x.ref->>'version')::integer)
    JOIN mcp_credential c ON (c.credential_id,c.version)=
        ((p.draft->>'credential_id')::bigint,(p.draft->>'credential_version')::integer)
    LEFT JOIN agent_publication a ON (a.scope_id,a.resource_id,a.version)=(x.scope_id,x.resource_id,x.version)
    WHERE trial_domain(x.trial_id) AND x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND ((x.ref->>'origin'='personal' AND p.scope_id=x.scope_id) OR
           (x.ref->>'origin'='shared' AND p.scope_id IS NULL AND (p.org_id,p.workspace_id)=(m.org_id,m.workspace_id)))
       AND m.enabled AND w.archived_at IS NULL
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

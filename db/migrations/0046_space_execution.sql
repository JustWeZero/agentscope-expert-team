-- Bind the immutable source to a member-owned resource. The member reference
-- contains just IDs. The shared definition and credential remain workspace-owned.
CREATE FUNCTION bind_space_definition(k bigint,v integer,sig bytea) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    p public.space_agent_publication;
    doc jsonb;
    capacity integer;
    mid bigint;
    rid bigint;
    ref uuid := gen_random_uuid();
    tool_label text;
    tool_hash bytea;
    tid bigint;
    edition integer;
BEGIN
    SELECT a.* INTO STRICT p FROM public.space_agent_publication a
    WHERE (a.agent_id,a.version)=(k,v) AND a.disabled_at IS NULL
      AND public.in_space(a.org_id,a.workspace_id,false) FOR SHARE OF a;
    PERFORM pg_advisory_xact_lock(hashtextextended('space-agent:'||sid||':'||k,0));
    SELECT resource_id INTO rid FROM public.space_agent_reference
        WHERE (scope_id,agent_id,version)=(sid,k,v);
    IF FOUND THEN RETURN rid; END IF;
    PERFORM FROM public.space_candidate c JOIN public.space_agent_publication t ON
        (t.org_id,t.workspace_id,t.agent_id,t.version)=(c.org_id,c.workspace_id,c.candidate_id,c.candidate_version)
        WHERE (c.agent_id,c.version)=(k,v) ORDER BY c.candidate_id FOR SHARE OF t;
    PERFORM FROM public.space_agent_skill a JOIN public.space_skill s ON
        (s.org_id,s.workspace_id,s.package_id,s.version)=(a.org_id,a.workspace_id,a.package_id,a.skill_version)
        WHERE (a.agent_id,a.version)=(k,v) ORDER BY a.package_id FOR SHARE OF s;
    SELECT (m.settings->>'context_limit')::integer,r.content INTO STRICT capacity,doc
    FROM public.space_release m JOIN public.space_agent_revision r USING(org_id,workspace_id)
    WHERE (m.id,m.version)=(p.model_id,p.model_version) AND m.status='published'
      AND (r.agent_id,r.revision)=(k,p.source_revision) FOR SHARE OF m;
    PERFORM FROM public.space_agent_state s WHERE (s.agent_id,s.version)=(k,v) AND s.available;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    mid:=public.copy_space_model(p.model_id,sig);
    PERFORM FROM public.resource_version m WHERE (m.scope_id,m.resource_id,m.version)=(sid,mid,1)
        AND m.content_hash=sig AND m.revoked_at IS NULL FOR SHARE;
    IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
    INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'agent','catalog/workspace/'||k) ON CONFLICT DO NOTHING;
    SELECT resource_id INTO STRICT rid FROM public.resource
        WHERE (scope_id,kind,name)=(sid,'agent','catalog/workspace/'||k) FOR UPDATE;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,rid,v,sha256(sha256(convert_to(doc::text,'UTF8'))||sig),ref);
    INSERT INTO public.model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
        VALUES(sid,rid,v,ref,mid,1,'live',capacity);
    INSERT INTO public.space_agent_reference VALUES(sid,p.org_id,p.workspace_id,k,v,rid);
    INSERT INTO public.capability_expert_pin VALUES(sid,rid,v,'[]',doc->'skills');
    FOR tool_label,tool_hash IN SELECT key,decode(value,'hex') FROM jsonb_each_text(p.native_refs) ORDER BY key LOOP
        INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'tool','native:'||tool_label) ON CONFLICT DO NOTHING;
        SELECT resource_id INTO STRICT tid FROM public.resource
            WHERE (scope_id,kind,name)=(sid,'tool','native:'||tool_label) FOR UPDATE;
        SELECT version INTO edition FROM public.resource_version
            WHERE (scope_id,resource_id)=(sid,tid) AND content_hash=tool_hash AND revoked_at IS NULL
            ORDER BY version DESC LIMIT 1 FOR SHARE;
        IF NOT FOUND THEN
            SELECT coalesce(max(version),0)+1 INTO edition FROM public.resource_version
                WHERE (scope_id,resource_id)=(sid,tid);
            INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
                VALUES(sid,tid,edition,tool_hash,gen_random_uuid());
        END IF;
        INSERT INTO public.native_binding(scope_id,resource_id,version,name,tool_id,tool_version)
            VALUES(sid,rid,v,tool_label,tid,edition);
    END LOOP;
    RETURN rid;
END $$;
REVOKE ALL ON FUNCTION bind_space_definition(bigint,integer,bytea) FROM PUBLIC;

-- Hidden per-admin trial snapshots let the existing trial machinery keep its
-- revision FKs, namespace, private receipts and no-tool simulation mode.
ALTER TABLE agent_draft ADD COLUMN space_trial boolean NOT NULL DEFAULT false;
CREATE POLICY private_only ON agent_draft AS RESTRICTIVE USING (NOT space_trial);
DROP TRIGGER guard_revision ON agent_draft;
CREATE TRIGGER guard_revision BEFORE INSERT OR UPDATE ON agent_draft FOR EACH ROW
    WHEN (NOT NEW.space_trial) EXECUTE FUNCTION guard_agent_draft_revision();
CREATE FUNCTION prepare_space_trial(k bigint,rev integer) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    doc jsonb;
BEGIN
    SELECT r.content INTO doc FROM public.space_agent d JOIN public.space_agent_revision r
        USING(org_id,workspace_id,agent_id,revision)
        WHERE (d.agent_id,d.revision)=(k,rev) AND d.kind='native'
          AND public.in_space(d.org_id,d.workspace_id,true) FOR SHARE OF d;
    IF NOT FOUND THEN RETURN false; END IF;
    INSERT INTO public.agent_draft(scope_id,agent_id,kind,revision,create_key,create_hash,space_trial)
        OVERRIDING SYSTEM VALUE VALUES(sid,k,'native',rev,sha256(convert_to('space-trial:'||k,'UTF8')),
            sha256(convert_to(doc::text,'UTF8')),true)
        ON CONFLICT(scope_id,agent_id) DO UPDATE SET revision=excluded.revision
        WHERE agent_draft.space_trial AND agent_draft.revision<excluded.revision;
    INSERT INTO public.agent_draft_revision(scope_id,agent_id,revision,name,content)
        VALUES(sid,k,rev,doc->>'name',doc) ON CONFLICT DO NOTHING;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION prepare_space_trial(bigint,integer) FROM PUBLIC;

-- Preserve all existing frozen bindings and add shared ones without copying a draft.
DO $$
BEGIN
    EXECUTE 'CREATE VIEW personal_frozen_agent WITH (security_barrier=true) AS ' ||
        pg_get_viewdef('public.frozen_agent'::regclass);
END $$;
CREATE OR REPLACE VIEW frozen_agent WITH (security_barrier=true) AS
    SELECT f.scope_id,f.resource_id,f.version,f.kind,f.name,f.definition,f.native_refs,
        f.available AND (NOT d.space_trial OR in_space(m.org_id,m.workspace_id,true)) AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(f.definition::jsonb->'candidates') i
            WHERE i->>'origin'='shared' AND NOT EXISTS (
                SELECT FROM space_direct_state s WHERE
                   (s.org_id,s.workspace_id,s.agent_id,s.version)=(m.org_id,m.workspace_id,
                     (i->>'id')::bigint,(i->>'version')::integer) AND s.kind='native' AND s.available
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

-- Retain the original target shape and add the effective source.
CREATE OR REPLACE VIEW chat_target WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,b.name,c.context_limit,
           coalesce(d.kind,x.kind,s.kind,'native') AS kind,coalesce(d.is_default,s.preferred,false) AS preferred,
           coalesce(p.agent_id,s.agent_id) AS agent_id,coalesce(r.content,s.summary) AS content,x.builtins,
           CASE WHEN y.agent_id IS NOT NULL THEN 'shared'
                WHEN p.agent_id IS NOT NULL THEN 'personal' ELSE 'preset' END AS origin
    FROM preset_release b LEFT JOIN context_capacity c USING(scope_id,resource_id,version)
    LEFT JOIN agent_publication p USING(scope_id,resource_id,version)
    LEFT JOIN agent_draft d ON (d.scope_id,d.agent_id)=(p.scope_id,p.agent_id)
    LEFT JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=(p.scope_id,p.agent_id,p.source_revision)
    LEFT JOIN received_items() x ON (x.resource_id,x.version)=(b.resource_id,b.version)
    LEFT JOIN space_agent_reference y ON (y.scope_id,y.resource_id,y.version)=(b.scope_id,b.resource_id,b.version)
    LEFT JOIN space_agent_items s ON (s.agent_id,s.version)=(y.agent_id,y.version)
    WHERE b.available AND p.disabled_at IS NULL
      AND b.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

CREATE OR REPLACE VIEW agent_trial_index WITH (security_barrier=true) AS
    SELECT t.scope_id,t.trial_id,t.agent_id,t.draft_revision,t.mode,t.permissions,t.created_at,t.hidden_at,
           c.conversation_id,r.root_id,r.state, CASE WHEN d.space_trial THEN 'shared' ELSE 'personal' END AS origin
    FROM agent_trial t JOIN conversation c USING(scope_id,trial_id)
    JOIN membership m USING(scope_id) JOIN workspace w USING(org_id,workspace_id)
    JOIN agent_draft d USING(scope_id,agent_id)
    JOIN LATERAL (SELECT x.root_id,x.state FROM root_task x
        WHERE (x.scope_id,x.conversation_id)=(c.scope_id,c.conversation_id)
        ORDER BY x.root_id DESC LIMIT 1) r ON true
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND m.enabled AND w.archived_at IS NULL AND (NOT d.space_trial OR m.is_admin);

CREATE FUNCTION stop_space_definitions() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF TG_TABLE_NAME='space_skill' THEN
        UPDATE public.capability_package SET enabled=false,active_version=NULL
            WHERE space_pin AND (package_id,active_version)=(NEW.package_id,NEW.version);
    END IF;
    UPDATE public.resource_version v SET revoked_at=clock_timestamp()
        FROM public.space_agent_reference x JOIN public.space_agent_state s USING(org_id,workspace_id,agent_id,version)
        WHERE (x.org_id,x.workspace_id)=(NEW.org_id,NEW.workspace_id) AND NOT s.available
          AND (v.scope_id,v.resource_id,v.version)=(x.scope_id,x.resource_id,x.version) AND v.revoked_at IS NULL;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION stop_space_definitions() FROM PUBLIC;
CREATE TRIGGER stop_dependents AFTER UPDATE ON space_agent_publication FOR EACH ROW
    WHEN (NEW.disabled_at IS NOT NULL) EXECUTE FUNCTION stop_space_definitions();
CREATE TRIGGER stop_dependents AFTER UPDATE ON space_skill FOR EACH ROW
    WHEN (NEW.disabled_at IS NOT NULL) EXECUTE FUNCTION stop_space_definitions();
CREATE TRIGGER stop_dependents AFTER UPDATE ON space_release FOR EACH ROW
    WHEN (NEW.status='disabled') EXECUTE FUNCTION stop_space_definitions();

ALTER TABLE agent_binding ADD COLUMN trial_id bigint, ADD COLUMN trial_definition jsonb,
    ADD FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial,
    ADD CHECK ((trial_id IS NULL)=(trial_definition IS NULL)),
    DROP CONSTRAINT agent_binding_scope_id_agent_id_version_key,
    DROP CONSTRAINT agent_binding_scope_id_agent_id_revision_key;
CREATE UNIQUE INDEX formal_agent_binding_version ON agent_binding(scope_id,agent_id,version) WHERE trial_id IS NULL;
CREATE UNIQUE INDEX formal_agent_binding_revision ON agent_binding(scope_id,agent_id,revision) WHERE trial_id IS NULL;
CREATE UNIQUE INDEX trial_agent_binding ON agent_binding(scope_id,trial_id) WHERE trial_id IS NOT NULL;

CREATE FUNCTION trial_effective_definition(doc jsonb, mode text) RETURNS jsonb
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog AS $$
    SELECT CASE mode WHEN 'live' THEN doc WHEN 'simulate' THEN jsonb_set(doc,'{tools}',(
        SELECT coalesce(jsonb_agg(item ORDER BY ordinal),'[]'::jsonb)
        FROM jsonb_array_elements(doc->'tools') WITH ORDINALITY AS tools(item,ordinal)
        WHERE NOT item ? 'package_id' AND item->>'name' IN
            ('calculate','current_date','history','file_list','file_read','file_search','file_command')
    )) END
$$;
REVOKE ALL ON FUNCTION trial_effective_definition(jsonb,text) FROM PUBLIC;

-- The two entry points use the same locks and verify the same resource versions.
CREATE FUNCTION freeze_scoped_agent_binding(
    sid bigint, draft bigint, release integer, doc jsonb, signature bytea, builtins jsonb, trial bigint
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
    run_mode text;
BEGIN
    SELECT d.revision INTO STRICT head
    FROM public.agent_draft d JOIN public.agent_draft_revision r USING(scope_id,agent_id,revision)
    JOIN public.membership m USING(scope_id) JOIN public.workspace w USING(org_id,workspace_id)
    WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND (d.scope_id,d.agent_id)=(sid,draft) AND d.kind IN ('native','supervisor')
      AND m.enabled AND w.archived_at IS NULL AND r.content=doc
    FOR UPDATE OF d;
    IF trial IS NOT NULL THEN
        SELECT t.mode INTO STRICT run_mode FROM public.agent_trial t JOIN public.agent_draft d USING(scope_id,agent_id)
        WHERE (t.scope_id,t.trial_id,t.agent_id,t.draft_revision)=(sid,trial,draft,head)
          AND (d.kind='native' OR (d.kind='supervisor' AND t.mode='live')) AND release=1
          AND trial=nullif(current_setting('app.trial_id',true),'')::bigint
        FOR SHARE OF t;
        doc := public.trial_effective_definition(doc,run_mode);
        SELECT coalesce(jsonb_object_agg(n.key,n.value),'{}'::jsonb) INTO builtins
        FROM jsonb_each_text(builtins) n WHERE EXISTS (
            SELECT FROM jsonb_array_elements(doc->'tools') t
            WHERE NOT t ? 'package_id' AND t->>'name'=n.key
        );
    END IF;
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
    IF run_mode='live' AND mode_name<>'live' THEN RAISE NO_DATA_FOUND; END IF;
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
        WHERE (a.scope_id,a.agent_id)=(sid,draft) AND a.trial_id IS NULL AND trial IS NULL
        ORDER BY a.version DESC LIMIT 1;
    IF NOT FOUND THEN
        INSERT INTO public.resource(scope_id,kind,name,trial_id) VALUES (sid,'agent','catalog/'||gen_random_uuid(),trial)
            RETURNING resource_id INTO expert_id;
    END IF;
    expert_ref := gen_random_uuid();
    digest := sha256(convert_to(doc::text,'UTF8'));
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,expert_id,release,sha256(digest||signature),expert_ref);
    INSERT INTO public.model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
        VALUES(sid,expert_id,release,expert_ref,route_id,route_version,mode_name,window_size);
    INSERT INTO public.agent_binding VALUES(sid,expert_id,release,draft,head,builtins,trial,
        CASE WHEN trial IS NOT NULL THEN doc END);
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
REVOKE ALL ON FUNCTION freeze_scoped_agent_binding(bigint,bigint,integer,jsonb,bytea,jsonb,bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION freeze_agent_binding(
    sid bigint, draft bigint, release integer, doc jsonb, signature bytea, builtins jsonb
) RETURNS TABLE (expert_id bigint, expert_ref uuid, route_id bigint, route_version integer, digest bytea)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT * FROM public.freeze_scoped_agent_binding(sid,draft,release,doc,signature,builtins,NULL)
$$;

CREATE FUNCTION freeze_trial_binding(
    sid bigint, draft bigint, trial bigint, doc jsonb, signature bytea, builtins jsonb
) RETURNS TABLE (expert_id bigint, expert_ref uuid, route_id bigint, route_version integer, digest bytea)
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT * FROM public.freeze_scoped_agent_binding(sid,draft,1,doc,signature,builtins,trial)
    WHERE trial IS NOT NULL
$$;
REVOKE ALL ON FUNCTION freeze_trial_binding(bigint,bigint,bigint,jsonb,bytea,jsonb) FROM PUBLIC;

CREATE OR REPLACE VIEW frozen_agent WITH (security_barrier=true) AS
    SELECT a.scope_id,a.resource_id,a.version,d.kind,r.name,coalesce(a.trial_definition,r.content)::text AS definition,a.native_refs,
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

CREATE OR REPLACE VIEW base_preset_release WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,coalesce(f.name,a.name)::nonempty AS name,
           b.revoked_at IS NULL AND v.revoked_at IS NULL AND m.revoked_at IS NULL
              AND coalesce(f.available,true) AS available
    FROM model_binding b
    JOIN membership u USING(scope_id)
    JOIN resource a USING(scope_id,resource_id)
    JOIN resource_version v USING(scope_id,resource_id,version,binding_ref)
    JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    LEFT JOIN frozen_agent f ON (f.scope_id,f.resource_id,f.version)=(b.scope_id,b.resource_id,b.version)
    WHERE u.enabled AND a.kind='agent' AND trial_domain(a.trial_id) AND f.kind IS DISTINCT FROM 'supervisor'
      AND b.scope_id=nullif(current_setting('app.scope_id', true),'')::bigint;

CREATE OR REPLACE VIEW turn_stats WITH (security_barrier=true) AS
    SELECT t.scope_id,t.task_id,t.attempt_no,t.lease_epoch,
           round(sum(greatest(0,extract(epoch FROM c.finished_at-c.started_at)*1000))
               FILTER (WHERE c.finished_at IS NOT NULL))::bigint AS elapsed_ms,
           CASE WHEN bool_and(c.input_tokens IS NOT NULL) THEN sum(c.input_tokens)::bigint END AS input_tokens,
           CASE WHEN bool_and(c.output_tokens IS NOT NULL) THEN sum(c.output_tokens)::bigint END AS output_tokens
    FROM task t JOIN model_call c USING(scope_id,task_id)
    JOIN membership u USING(scope_id)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND (trial_dispatch_role() OR trial_task_visible(t.scope_id,t.task_id)) AND u.enabled AND NOT c.retry_safe
    GROUP BY t.scope_id,t.task_id,t.attempt_no,t.lease_epoch;

CREATE OR REPLACE VIEW context_calls WITH (security_barrier=true) AS
    SELECT r.scope_id,r.conversation_id,r.root_id,c.step_no,
           c.input_tokens+c.output_tokens AS tokens,
           (r.state='done' AND r.revision_no=t.revision_no AND c.request_id=o.final_request_id) AS answer,
           (c.outcome='sending' AND c.purpose='summary' AND t.state='running'
                AND c.lease_epoch=t.lease_epoch AND c.attempt_no=t.attempt_no AND t.due>clock_timestamp()) AS compressing,
           (summary.root_id IS NOT NULL) AS compressed,
           (c.input_tokens IS NULL AND NOT c.retry_safe AND
             (c.outcome<>'sending' OR t.state<>'running' OR c.lease_epoch<>t.lease_epoch
              OR c.attempt_no<>t.attempt_no OR t.due<=clock_timestamp())) AS missing,
           c.request_id,c.purpose,c.retry_of
    FROM model_call c
    JOIN membership u USING(scope_id)
    JOIN task t USING(scope_id,task_id)
    JOIN root_task r USING(scope_id,root_id)
    LEFT JOIN context_summary summary USING(scope_id,root_id)
    LEFT JOIN expert_output o ON (o.scope_id,o.task_id)=(c.scope_id,c.task_id) AND o.final_request_id IS NOT NULL
    WHERE c.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND (trial_dispatch_role() OR trial_task_visible(t.scope_id,t.task_id)) AND u.enabled;

CREATE OR REPLACE VIEW pending_writes WITH (security_barrier=true) AS
    SELECT scope_id,conversation_id,root_id,operation_id,observation,tracking,queryable,
           query_ref,marked_at,observed_at
    FROM operation JOIN task USING(scope_id,task_id) JOIN root_task USING(scope_id,root_id)
    JOIN membership USING(scope_id)
    WHERE scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND enabled AND trial_task_visible(scope_id,task_id)
      AND observation IN ('sending','accepted','unknown');

CREATE OR REPLACE VIEW result_scope WITH (security_barrier=true) AS
    SELECT t.scope_id,t.task_id,t.root_id,t.attempt_no,t.revision_no,x.call_id,
           u.name,u.ref,u.version,u.detail,u.structured,u.error,u.content,
           greatest(0,round(extract(epoch FROM x.finished_at-x.started_at)*1000))::bigint AS elapsed_ms
    FROM tool_result u JOIN tool_call x USING(scope_id,task_id,call_id)
    JOIN task t USING(scope_id,task_id,attempt_no)
    JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
    JOIN membership m USING(scope_id)
    JOIN preset_release b ON (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version)
    JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=
         (x.scope_id,x.source_id,x.source_version)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND trial_task_visible(t.scope_id,t.task_id) AND m.enabled AND b.available AND x.finished_at IS NOT NULL AND v.revoked_at IS NULL
      AND (t.state IN ('done','waiting','failed') OR (t.state='running' AND t.due>clock_timestamp()))
      AND (EXISTS (SELECT FROM preset_tool p WHERE
             (p.scope_id,p.resource_id,p.version,p.tool_id,p.tool_version)=
             (t.scope_id,t.resource_id,t.version,x.source_id,x.source_version)
             AND p.revoked_at IS NULL)
        OR EXISTS (
            SELECT FROM native_binding n
            WHERE (n.scope_id,n.resource_id,n.version,n.tool_id,n.tool_version)=
                  (t.scope_id,t.resource_id,t.version,x.source_id,x.source_version)
              AND n.revoked_at IS NULL
        )
        OR EXISTS (
            SELECT FROM capability_tool_source s
            JOIN capability_release cr USING(scope_id,package_id,version)
            JOIN capability_package cp USING(scope_id,package_id)
            JOIN capability_expert_pin pin USING(scope_id)
            JOIN resource_version actual ON (actual.scope_id,actual.resource_id,actual.version)=
                (s.scope_id,s.source_id,s.source_version)
            WHERE s.scope_id=t.scope_id AND actual.revoked_at IS NULL
              AND ((s.source_id,s.source_version)=(x.source_id,x.source_version) OR EXISTS (
                SELECT FROM capability_dispatch d
                JOIN capability_expert_control c ON (c.scope_id,c.expert_id,c.expert_version)=
                    (d.scope_id,t.resource_id,t.version)
                WHERE (d.scope_id,d.task_id,d.call_id)=(x.scope_id,x.task_id,x.call_id)
                  AND (c.source_id,c.source_version)=(x.source_id,x.source_version)
                  AND (d.target_id,d.target_version)=(s.source_id,s.source_version)
                  AND d.fingerprint=x.input_hash AND d.result IS NOT NULL
              ))
              AND cp.enabled AND cp.removed_at IS NULL AND cp.active_version=s.version AND NOT cr.drifted
              AND (pin.expert_id,pin.expert_version)=(t.resource_id,t.version)
              AND pin.tool_refs @> jsonb_build_array(jsonb_build_object(
                    'package_id',s.package_id::text,'version',s.version,'name',s.name,
                    'fingerprint',encode(actual.content_hash,'hex')))
        ));

CREATE OR REPLACE VIEW tool_activity WITH (security_barrier=true) AS
SELECT e.scope_id,e.task_id,e.attempt_no,e.event_id,
       coalesce(e.step_no,m.step_no) AS step_no,m.purpose,
       src.definition->>'name' AS name,
       CASE WHEN src.definition->'display_fields' ? d.field_name THEN d.field_name END AS field_name,
       CASE WHEN e.kind='tool.finished' AND src.definition->'display_fields' ? d.field_name
            THEN d.display_value END AS display_value,
       CASE WHEN e.kind='tool.finished' THEN d.error END AS error,
       CASE WHEN e.kind='tool.finished' THEN
           greatest(0,round(extract(epoch FROM x.finished_at-x.started_at)*1000))::bigint END AS elapsed_ms
FROM event e
JOIN membership u USING(scope_id)
JOIN task t USING(scope_id,task_id,attempt_no)
JOIN preset_release b USING(scope_id,resource_id,version)
LEFT JOIN checkpoint c ON (c.scope_id,c.task_id,c.attempt_no,c.event_id)=
    (e.scope_id,e.task_id,e.attempt_no,e.event_id) AND c.call_path='root'
LEFT JOIN model_call m ON m.request_id=c.request_id
LEFT JOIN tool_call x ON (x.scope_id,x.task_id,x.attempt_no)=(e.scope_id,e.task_id,e.attempt_no)
    AND (x.call_id=e.call_id OR x.request_id=c.request_id)
LEFT JOIN preset_tool p ON (p.scope_id,p.resource_id,p.version,p.tool_id,p.tool_version)=
    (t.scope_id,t.resource_id,t.version,x.source_id,x.source_version)
LEFT JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=(p.scope_id,p.tool_id,p.tool_version)
LEFT JOIN read_source src ON (src.scope_id,src.resource_id,src.version)=(v.scope_id,v.resource_id,v.version)
LEFT JOIN tool_display d ON (d.scope_id,d.task_id,d.call_id)=(x.scope_id,x.task_id,x.call_id)
WHERE e.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
  AND trial_task_visible(t.scope_id,t.task_id) AND u.enabled AND b.available AND p.revoked_at IS NULL AND v.revoked_at IS NULL
  AND (t.state IN ('done','waiting','failed') OR (t.state='running' AND t.due>clock_timestamp()))
  AND (e.kind IN ('tool.started','tool.finished','expert.intermediate') OR
       (e.kind='step.completed' AND m.request_id IS NOT NULL))
  AND (e.lease_epoch=t.lease_epoch OR (e.lease_epoch<t.lease_epoch AND (
        (e.kind='step.completed' AND c.lease_epoch=e.lease_epoch)
        OR (e.kind='expert.intermediate' AND e.step_no=x.step_no)
        OR (e.kind IN ('tool.started','tool.finished') AND e.step_no=x.step_no+1
            AND x.finished_at IS NOT NULL AND EXISTS (
                SELECT FROM checkpoint saved WHERE
                    (saved.scope_id,saved.task_id,saved.attempt_no,saved.call_path,saved.step_no)=
                    (x.scope_id,x.task_id,x.attempt_no,x.call_path,e.step_no)))
  )))
  AND (x.call_id IS NULL OR src.resource_id IS NOT NULL)
  AND EXISTS (SELECT FROM tool_call a WHERE
      (a.scope_id,a.task_id,a.attempt_no)=(e.scope_id,e.task_id,e.attempt_no));

CREATE OR REPLACE FUNCTION erase_conversation(expected_scope bigint,cid bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
BEGIN
    IF sid IS DISTINCT FROM expected_scope THEN RETURN false; END IF;
    PERFORM 1 FROM public.membership WHERE scope_id=sid AND enabled FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM public.conversation
      WHERE scope_id=sid AND conversation_id=cid AND trial_id IS NULL FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM t.task_id FROM public.task t JOIN public.root_task r USING(scope_id,root_id)
      WHERE r.scope_id=sid AND r.conversation_id=cid ORDER BY t.task_id FOR UPDATE OF t;
    DELETE FROM public.conversation WHERE scope_id=sid AND conversation_id=cid;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION erase_conversation(bigint,bigint) FROM PUBLIC;

CREATE TABLE agent_trial_memory (
    scope_id bigint,
    trial_id bigint,
    name nonempty,
    body nonempty NOT NULL,
    version integer NOT NULL DEFAULT 1 CHECK (version>0),
    PRIMARY KEY (scope_id,trial_id,name),
    FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_trial_memory FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('body','version');

CREATE TABLE agent_trial_effect (
    scope_id bigint,
    task_id bigint,
    call_id nonempty,
    trial_id bigint NOT NULL,
    receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt)='object'),
    PRIMARY KEY (scope_id,task_id,call_id),
    FOREIGN KEY (scope_id,task_id,call_id) REFERENCES tool_call ON DELETE CASCADE,
    FOREIGN KEY (scope_id,trial_id) REFERENCES agent_trial
);
CREATE TRIGGER fixed BEFORE UPDATE ON agent_trial_effect FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE agent_trial_memory ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_trial_effect ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON agent_trial_memory USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE POLICY own ON agent_trial_effect USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

CREATE FUNCTION guard_trial_memory_write() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF TG_TABLE_NAME='native_memory' THEN
        IF EXISTS (SELECT FROM public.resource r WHERE (r.scope_id,r.resource_id)=(NEW.scope_id,NEW.resource_id)
                   AND r.trial_id IS NOT NULL) THEN
            RAISE EXCEPTION 'trial cannot write formal memory' USING ERRCODE='23514';
        END IF;
    ELSIF NOT EXISTS (SELECT FROM public.agent_trial t
        WHERE (t.scope_id,t.trial_id)=(NEW.scope_id,NEW.trial_id) AND t.mode='live') THEN
        RAISE EXCEPTION 'trial mode cannot write memory' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_trial_memory_write() FROM PUBLIC;
CREATE TRIGGER trial_memory_domain BEFORE INSERT OR UPDATE ON native_memory FOR EACH ROW
    EXECUTE FUNCTION guard_trial_memory_write();
CREATE TRIGGER trial_memory_domain BEFORE INSERT OR UPDATE ON agent_trial_memory FOR EACH ROW
    EXECUTE FUNCTION guard_trial_memory_write();

CREATE FUNCTION guard_trial_effect() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF NOT EXISTS (
        SELECT FROM public.task t JOIN public.resource r USING(scope_id,resource_id)
        JOIN public.agent_trial trial USING(scope_id,trial_id)
        WHERE (t.scope_id,t.task_id,r.trial_id)=(NEW.scope_id,NEW.task_id,NEW.trial_id) AND trial.mode='live'
    ) THEN
        RAISE EXCEPTION 'trial effect must belong to its live execution' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION guard_trial_effect() FROM PUBLIC;
CREATE TRIGGER guard_trial_effect BEFORE INSERT ON agent_trial_effect
    FOR EACH ROW EXECUTE FUNCTION guard_trial_effect();

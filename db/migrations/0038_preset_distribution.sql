CREATE TABLE preset_policy (
    grant_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    org_id bigint NOT NULL REFERENCES organization,
    source_scope bigint NOT NULL,
    agent_id bigint NOT NULL,
    version integer NOT NULL,
    all_spaces boolean NOT NULL,
    include_future boolean NOT NULL CHECK (NOT include_future OR all_spaces),
    workspace_ids bigint[] NOT NULL CHECK (cardinality(workspace_ids)>0),
    revoked_at timestamptz,
    FOREIGN KEY (source_scope,agent_id,version) REFERENCES agent_publication
);
CREATE FUNCTION preset_range(keys bigint[]) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT pg_catalog.md5(keys::text)
$$;
CREATE UNIQUE INDEX unique_distribution ON preset_policy(source_scope,agent_id,version,all_spaces,
    include_future,preset_range(workspace_ids)) WHERE revoked_at IS NULL;
CREATE TRIGGER fixed BEFORE UPDATE ON preset_policy FOR EACH ROW EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER revoke BEFORE UPDATE ON preset_policy FOR EACH ROW EXECUTE FUNCTION revoke_once();

CREATE TABLE preset_restriction (
    org_id bigint,
    workspace_id bigint,
    source_scope bigint,
    agent_id bigint,
    PRIMARY KEY (org_id,workspace_id,source_scope,agent_id),
    FOREIGN KEY (org_id,workspace_id) REFERENCES workspace ON DELETE CASCADE,
    FOREIGN KEY (source_scope,agent_id) REFERENCES agent_draft
);

CREATE TABLE preset_receiver (
    scope_id bigint,
    source_scope bigint,
    agent_id bigint,
    version integer,
    resource_id bigint NOT NULL,
    model_id bigint NOT NULL,
    PRIMARY KEY (scope_id,source_scope,agent_id,version),
    UNIQUE (scope_id,resource_id,version),
    UNIQUE (scope_id,model_id,version),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES model_binding,
    FOREIGN KEY (scope_id,model_id,version) REFERENCES resource_version,
    FOREIGN KEY (source_scope,agent_id,version) REFERENCES agent_publication
);

CREATE VIEW preset_author WITH (security_barrier=true) AS
    SELECT u.scope_id,u.org_id,u.workspace_id,u.principal_id,
           u.enabled AND w.archived_at IS NULL AND (o.is_owner OR o.is_admin) AND w.kind='personal' AS active
    FROM membership u JOIN workspace w USING(org_id,workspace_id) JOIN principal o USING(org_id,principal_id);

CREATE VIEW preset_model WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,b.context_limit,m.binding_ref AS route_ref,
           m.content_hash AS signature,e.content_hash AS agent_hash,ab.revision,
           b.revoked_at IS NULL AND e.revoked_at IS NULL AND m.revoked_at IS NULL
            AND b.mode='live' AND s.status='published'
            AND pin.tool_refs='[]'::jsonb AND pin.skill_refs='[]'::jsonb AS active
    FROM model_binding b
    JOIN agent_binding ab USING(scope_id,resource_id,version)
    JOIN resource_version e USING(scope_id,resource_id,version)
    JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN model_release s ON (s.scope_id,s.route_ref)=(m.scope_id,m.binding_ref)
    JOIN capability_expert_pin pin ON (pin.scope_id,pin.expert_id,pin.expert_version)=(b.scope_id,b.resource_id,b.version);

CREATE VIEW preset_source WITH (security_barrier=true) AS
    SELECT p.scope_id AS source_scope,p.agent_id,p.version,p.resource_id,d.kind,r.name,r.content,
           u.org_id,u.workspace_id,u.principal_id,b.context_limit,b.route_ref,b.signature,b.agent_hash,
           (p.disabled_at IS NULL AND u.active AND b.active AND p.source_revision=b.revision
            AND NOT EXISTS (
                SELECT FROM native_binding x JOIN resource_version v
                    ON (v.scope_id,v.resource_id,v.version)=(x.scope_id,x.tool_id,x.tool_version)
                WHERE (x.scope_id,x.resource_id,x.version)=(b.scope_id,b.resource_id,b.version)
                  AND (x.revoked_at IS NOT NULL OR v.revoked_at IS NOT NULL)
            )) AS available
    FROM agent_publication p JOIN agent_draft d USING(scope_id,agent_id)
    JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=(p.scope_id,p.agent_id,p.source_revision)
    JOIN preset_author u ON u.scope_id=p.scope_id
    JOIN preset_model b ON (b.scope_id,b.resource_id,b.version)=(p.scope_id,p.resource_id,p.version);

CREATE VIEW preset_entitlement WITH (security_barrier=true) AS
    SELECT s.*,w.workspace_id AS target
    FROM preset_source s JOIN workspace w USING(org_id)
    WHERE s.available AND w.archived_at IS NULL AND EXISTS (
        SELECT FROM preset_policy g WHERE (g.source_scope,g.agent_id,g.version)=(s.source_scope,s.agent_id,s.version)
          AND g.revoked_at IS NULL AND (g.include_future OR w.workspace_id=ANY(g.workspace_ids))
    ) AND NOT EXISTS (
        SELECT FROM preset_restriction x WHERE (x.org_id,x.workspace_id,x.source_scope,x.agent_id)
            =(w.org_id,w.workspace_id,s.source_scope,s.agent_id)
    );

CREATE VIEW received_preset WITH (security_barrier=true) AS
    SELECT x.scope_id,x.resource_id,x.model_id,x.version,t.kind,t.name,t.content::text AS definition,
           t.source_scope,t.org_id,t.workspace_id,t.principal_id,t.route_ref,
           t.available AND u.enabled AND w.archived_at IS NULL
           AND b.revoked_at IS NULL AND r.revoked_at IS NULL AND e.revoked_at IS NULL AND NOT EXISTS (
               SELECT FROM native_binding n JOIN resource_version v ON
                   (v.scope_id,v.resource_id,v.version)=(n.scope_id,n.tool_id,n.tool_version)
               WHERE (n.scope_id,n.resource_id,n.version)=(x.scope_id,x.resource_id,x.version)
                 AND (n.revoked_at IS NOT NULL OR v.revoked_at IS NOT NULL)
           ) AND EXISTS (
               SELECT FROM preset_entitlement v WHERE (v.target,v.source_scope,v.agent_id,v.version)=
                    (u.workspace_id,x.source_scope,x.agent_id,x.version)
           ) AND NOT EXISTS (
               SELECT FROM jsonb_array_elements(t.content->'candidates') c
               WHERE c->>'origin'<>'personal' OR NOT EXISTS (
                   SELECT FROM preset_entitlement dep WHERE (dep.target,dep.source_scope,dep.agent_id,dep.version)=
                       (u.workspace_id,x.source_scope,(c->>'id')::bigint,(c->>'version')::integer)
               )
           ) AS available
    FROM preset_receiver x JOIN membership u USING(scope_id)
    JOIN workspace w USING(org_id,workspace_id)
    JOIN model_binding b ON (b.scope_id,b.resource_id,b.version)=(x.scope_id,x.resource_id,x.version)
    JOIN resource_version r ON (r.scope_id,r.resource_id,r.version)=(x.scope_id,x.model_id,x.version)
    JOIN resource_version e ON (e.scope_id,e.resource_id,e.version)=(x.scope_id,x.resource_id,x.version)
    JOIN preset_source t ON (t.source_scope,t.agent_id,t.version,t.org_id)=(x.source_scope,x.agent_id,x.version,u.org_id)
    WHERE x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

CREATE FUNCTION provision_presets(member bigint, source bigint DEFAULT NULL, selected bigint DEFAULT NULL, edition integer DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    item record;
    link uuid;
    agent bigint;
    model bigint;
    tool bigint;
    builtin record;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('preset-member:'||member,0));
    FOR item IN
        SELECT t.* FROM public.membership m JOIN public.preset_source t ON t.org_id=m.org_id
        WHERE m.scope_id=member AND m.enabled AND t.available
          AND (source IS NULL OR (t.source_scope,t.agent_id,t.version)=(source,selected,edition))
          AND EXISTS (SELECT FROM public.preset_policy g
             WHERE (g.source_scope,g.agent_id,g.version)=(t.source_scope,t.agent_id,t.version)
               AND g.revoked_at IS NULL AND (g.include_future OR m.workspace_id=ANY(g.workspace_ids)))
          AND NOT EXISTS (SELECT FROM public.preset_receiver x
             WHERE (x.scope_id,x.source_scope,x.agent_id,x.version)=(member,t.source_scope,t.agent_id,t.version))
    LOOP
        SELECT x.resource_id,x.model_id INTO agent,model FROM public.preset_receiver x
        WHERE (x.scope_id,x.source_scope,x.agent_id)=(member,item.source_scope,item.agent_id) LIMIT 1;
        IF NOT FOUND THEN
            INSERT INTO public.resource(scope_id,kind,name) VALUES(member,'agent','preset/agent/'||gen_random_uuid())
                RETURNING resource_id INTO agent;
            INSERT INTO public.resource(scope_id,kind,name) VALUES(member,'model','preset/model/'||gen_random_uuid())
                RETURNING resource_id INTO model;
        END IF;
        link := gen_random_uuid();
        INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref) VALUES
            (member,model,item.version,item.signature,gen_random_uuid()),
            (member,agent,item.version,item.agent_hash,link);
        INSERT INTO public.model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
            VALUES(member,agent,item.version,link,model,item.version,'live',item.context_limit);
        INSERT INTO public.preset_receiver VALUES(member,item.source_scope,item.agent_id,item.version,agent,model);
        FOR builtin IN SELECT x.name,v.content_hash FROM public.native_binding x
            JOIN public.resource_version v ON (v.scope_id,v.resource_id,v.version)=(x.scope_id,x.tool_id,x.tool_version)
            WHERE (x.scope_id,x.resource_id,x.version)=(item.source_scope,item.resource_id,item.version)
              AND x.revoked_at IS NULL AND v.revoked_at IS NULL
        LOOP
            INSERT INTO public.resource(scope_id,kind,name) VALUES(member,'tool','preset/tool/'||gen_random_uuid())
                RETURNING resource_id INTO tool;
            INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
                VALUES(member,tool,1,builtin.content_hash,gen_random_uuid());
            INSERT INTO public.native_binding(scope_id,resource_id,version,name,tool_id,tool_version)
                VALUES(member,agent,item.version,builtin.name,tool,1);
        END LOOP;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION provision_presets(bigint,bigint,bigint,integer) FROM PUBLIC;

CREATE FUNCTION inherit_presets() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('preset-distribution:'||NEW.org_id,0));
    IF EXISTS (SELECT FROM public.preset_policy g WHERE g.org_id=NEW.org_id AND g.revoked_at IS NULL) THEN
        PERFORM public.provision_presets(NEW.scope_id);
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER inherit_presets AFTER INSERT OR UPDATE OF enabled ON membership
    FOR EACH ROW WHEN (NEW.enabled) EXECUTE FUNCTION inherit_presets();

CREATE FUNCTION publish_policy() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    member bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('preset-distribution:'||NEW.org_id,0));
    IF NOT EXISTS (SELECT FROM public.preset_source s
        WHERE (s.org_id,s.source_scope,s.agent_id,s.version)=(NEW.org_id,NEW.source_scope,NEW.agent_id,NEW.version)
          AND s.available) THEN
        RAISE NO_DATA_FOUND;
    END IF;
    FOR member IN SELECT m.scope_id FROM public.membership m
        WHERE m.org_id=NEW.org_id AND m.enabled AND (NEW.include_future OR m.workspace_id=ANY(NEW.workspace_ids))
        ORDER BY m.scope_id
    LOOP
        PERFORM public.provision_presets(member,NEW.source_scope,NEW.agent_id,NEW.version);
    END LOOP;
    RETURN NEW;
END $$;
CREATE TRIGGER dispatch_preset AFTER INSERT ON preset_policy FOR EACH ROW EXECUTE FUNCTION publish_policy();

REVOKE ALL ON FUNCTION inherit_presets(),publish_policy() FROM PUBLIC;

CREATE FUNCTION preset_operator(org bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (SELECT FROM public.membership u JOIN public.principal p USING(org_id,principal_id)
        JOIN public.workspace w USING(org_id,workspace_id)
        WHERE u.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND u.org_id=org AND u.enabled AND w.archived_at IS NULL AND (p.is_owner OR p.is_admin))
$$;
REVOKE ALL ON FUNCTION preset_operator(bigint) FROM PUBLIC;

ALTER TABLE preset_policy ENABLE ROW LEVEL SECURITY;
CREATE POLICY manage ON preset_policy FOR SELECT USING (preset_operator(org_id));
CREATE POLICY apply ON preset_policy FOR INSERT WITH CHECK (
    source_scope=nullif(current_setting('app.scope_id',true),'')::bigint AND preset_operator(org_id)
);
CREATE POLICY withdraw ON preset_policy FOR UPDATE USING (preset_operator(org_id));
ALTER TABLE preset_restriction ENABLE ROW LEVEL SECURITY;
CREATE POLICY manage ON preset_restriction FOR SELECT USING (preset_operator(org_id));
CREATE POLICY restrict_local ON preset_restriction USING (in_space(org_id,workspace_id,true));

-- Lists for the API never expose model or connection configuration across workspaces.
CREATE VIEW preset_grants WITH (security_barrier=true) AS
    SELECT g.grant_id,g.source_scope,g.agent_id,s.name,g.version,g.all_spaces,g.include_future,
        CASE WHEN preset_operator(g.org_id) THEN g.workspace_ids ELSE ARRAY[u.workspace_id] END AS workspace_ids,
        x.workspace_id IS NOT NULL AS restricted, g.revoked_at IS NOT NULL AS revoked,
        in_space(u.org_id,u.workspace_id,true) AND (g.include_future OR u.workspace_id=ANY(g.workspace_ids)) AS can_restrict
    FROM preset_policy g JOIN membership u USING(org_id)
    JOIN preset_source s ON (s.source_scope,s.agent_id,s.version)=(g.source_scope,g.agent_id,g.version)
    LEFT JOIN preset_restriction x ON (x.org_id,x.workspace_id,x.source_scope,x.agent_id)=
        (u.org_id,u.workspace_id,g.source_scope,g.agent_id)
    WHERE u.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND u.enabled
      AND (preset_operator(g.org_id) OR
           (in_space(u.org_id,u.workspace_id,true) AND (g.include_future OR u.workspace_id=ANY(g.workspace_ids))));

CREATE VIEW preset_copy_fields WITH (security_barrier=true) AS
    SELECT resource_id,name,kind,version,
           jsonb_build_object('name',name,'responsibilities',definition::jsonb->'responsibilities',
               'instructions',definition::jsonb->'instructions','input_description',definition::jsonb->'input_description',
               'output_description',definition::jsonb->'output_description','limits',definition::jsonb->'limits') AS content,
           definition::jsonb->'tools' AS builtins
    FROM received_preset WHERE available;

-- Keep the unconfigured path independent of the permission graph's planning cost.
CREATE FUNCTION received_items() RETURNS SETOF public.preset_copy_fields
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF EXISTS (SELECT FROM public.preset_receiver x
        WHERE x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint) THEN
        RETURN QUERY SELECT * FROM public.preset_copy_fields;
    END IF;
END $$;
CREATE VIEW preset_items WITH (security_barrier=true) AS SELECT * FROM received_items();

CREATE FUNCTION received_status() RETURNS TABLE(
    scope_id bigint,resource_id bigint,version integer,name text,kind text,available boolean
) LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF EXISTS (SELECT FROM public.preset_receiver x
        WHERE x.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint) THEN
        RETURN QUERY SELECT d.scope_id,d.resource_id,d.version,d.name,d.kind,d.available FROM public.received_preset d;
    END IF;
END $$;
REVOKE ALL ON FUNCTION received_items(),received_status() FROM PUBLIC;

CREATE VIEW preset_dependencies WITH (security_barrier=true) AS
    SELECT v.source_scope,v.agent_id,v.version,v.target
    FROM preset_entitlement v
    WHERE v.source_scope=nullif(current_setting('app.scope_id',true),'')::bigint AND preset_operator(v.org_id);

CREATE VIEW distributable WITH (security_barrier=true) AS
    SELECT s.agent_id,s.version,s.available FROM preset_source s
    WHERE s.source_scope=nullif(current_setting('app.scope_id',true),'')::bigint AND preset_operator(s.org_id);

CREATE FUNCTION bound_preset_model(link uuid) RETURNS SETOF public.model_release
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT r.* FROM public.model_binding b
    JOIN public.received_preset d ON (d.scope_id,d.resource_id,d.version)=(b.scope_id,b.resource_id,b.version)
    JOIN public.model_release r ON (r.scope_id,r.route_ref)=(d.source_scope,d.route_ref)
    WHERE b.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND b.binding_ref=link AND b.revoked_at IS NULL AND d.available AND d.kind='native'
      AND r.status='published' AND b.context_limit=r.context_limit
$$;
REVOKE ALL ON FUNCTION bound_preset_model(uuid) FROM PUBLIC;

CREATE VIEW base_preset_release WITH (security_barrier=true) AS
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

CREATE OR REPLACE VIEW preset_release WITH (security_barrier=true) AS
    SELECT p.scope_id,p.resource_id,p.version,coalesce(d.name,p.name)::nonempty AS name,
           p.available AND (x.resource_id IS NULL OR d.available IS TRUE) AS available
    FROM base_preset_release p
    LEFT JOIN preset_receiver x USING(scope_id,resource_id,version)
    LEFT JOIN received_status() d USING(scope_id,resource_id,version)
    WHERE d.kind IS DISTINCT FROM 'supervisor';

-- A delegated expert is not a delegated model.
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
      AND NOT EXISTS (
          SELECT FROM public.preset_receiver x
          WHERE (x.scope_id,x.resource_id,x.version)=(b.scope_id,b.resource_id,b.version)
      )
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

ALTER TABLE management_event DROP CONSTRAINT management_event_operation_check;
ALTER TABLE management_event ADD CHECK (operation IN (
    'preferences.update','prompt.create','prompt.update','prompt.delete',
    'registration.update','registration.invite','model.create','model.verify',
    'model.verified','model.unknown','model.failed','model.publish','model.disable',
    'variable.create','variable.rotate','variable.revoke','variable.delete',
    'space_model.create','space_model.verify','space_model.verified','space_model.unknown',
    'space_model.failed','space_model.publish','space_model.disable','space_model.bind',
    'preset.apply','preset.revoke','preset.restrict','preset.copy'
));

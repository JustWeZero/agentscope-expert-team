-- Allocate IDs from the existing sequences. A trial or skill pin can therefore
-- never collide with a private draft or package in the same member scope.
CREATE TABLE space_agent (
    org_id bigint NOT NULL, workspace_id bigint NOT NULL,
    agent_id bigint NOT NULL DEFAULT nextval('agent_draft_agent_id_seq'),
    kind text NOT NULL CHECK (kind IN ('native','supervisor')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision>0),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80 AND name=btrim(name)),
    is_default boolean NOT NULL DEFAULT false CHECK (NOT is_default OR kind='supervisor'),
    PRIMARY KEY (org_id,workspace_id,agent_id), UNIQUE(agent_id),
    UNIQUE (org_id,workspace_id,name),
    FOREIGN KEY (org_id,workspace_id) REFERENCES workspace
);
CREATE UNIQUE INDEX space_agent_one_default ON space_agent(org_id,workspace_id) WHERE is_default;
CREATE TRIGGER fixed BEFORE UPDATE ON space_agent FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('revision','name','is_default');
CREATE TRIGGER guard_revision BEFORE INSERT OR UPDATE ON space_agent FOR EACH ROW
    EXECUTE FUNCTION guard_agent_draft_revision();

CREATE TABLE space_agent_revision (
    org_id bigint, workspace_id bigint, agent_id bigint, revision integer CHECK(revision>0),
    content jsonb NOT NULL CHECK (jsonb_typeof(content)='object'
        AND content->>'name' IS NOT NULL AND content->>'connection' IS NULL
        AND (content->>'model' IS NULL OR content->'model'->>'origin'='shared')
        AND NOT jsonb_path_exists(content,'$.tools[*] ? (exists(@.package_id))')
        AND NOT jsonb_path_exists(content,'$.candidates[*] ? (@.origin != "shared" || @.version == null)')),
    PRIMARY KEY(org_id,workspace_id,agent_id,revision),
    FOREIGN KEY (org_id,workspace_id,agent_id) REFERENCES space_agent
);
CREATE TRIGGER fixed BEFORE UPDATE ON space_agent_revision FOR EACH ROW EXECUTE FUNCTION fixed_fields();
ALTER TABLE space_agent ADD FOREIGN KEY(org_id,workspace_id,agent_id,revision)
    REFERENCES space_agent_revision DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE space_skill (
    org_id bigint, workspace_id bigint,
    package_id bigint NOT NULL DEFAULT nextval('capability_package_package_id_seq'),
    version integer NOT NULL CHECK(version>0),
    name nonempty NOT NULL, skill jsonb NOT NULL, fingerprint digest256 NOT NULL,
    disabled_at timestamptz,
    PRIMARY KEY(org_id,workspace_id,package_id,version), UNIQUE(package_id,version),
    UNIQUE(org_id,workspace_id,name,version),
    CHECK (skill->>'name' IS NOT DISTINCT FROM name AND skill->>'text' IS NOT NULL
        AND NOT skill ?| ARRAY['credential_variable','endpoint','tools']),
    FOREIGN KEY(org_id,workspace_id) REFERENCES workspace
);
CREATE TRIGGER fixed BEFORE UPDATE ON space_skill FOR EACH ROW EXECUTE FUNCTION fixed_fields('disabled_at');
CREATE TRIGGER disable_once BEFORE UPDATE ON space_skill FOR EACH ROW EXECUTE FUNCTION guard_agent_disable();

ALTER TABLE space_release ADD UNIQUE(org_id,workspace_id,id,version);
CREATE TABLE space_agent_publication (
    org_id bigint, workspace_id bigint, agent_id bigint, version integer CHECK(version>0),
    source_revision integer NOT NULL,
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80 AND name=btrim(name)),
    model_id bigint NOT NULL, model_version integer NOT NULL,
    native_refs jsonb NOT NULL CHECK (jsonb_typeof(native_refs)='object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(), disabled_at timestamptz,
    PRIMARY KEY(org_id,workspace_id,agent_id,version),
    UNIQUE(org_id,workspace_id,agent_id,source_revision),
    FOREIGN KEY(org_id,workspace_id,agent_id,source_revision) REFERENCES space_agent_revision,
    FOREIGN KEY(org_id,workspace_id,model_id,model_version) REFERENCES space_release(org_id,workspace_id,id,version)
);
CREATE INDEX space_agent_models ON space_agent_publication(org_id,workspace_id,model_id,model_version);
CREATE TRIGGER fixed BEFORE UPDATE ON space_agent_publication FOR EACH ROW EXECUTE FUNCTION fixed_fields('disabled_at');
CREATE TRIGGER disable_once BEFORE UPDATE ON space_agent_publication FOR EACH ROW EXECUTE FUNCTION guard_agent_disable();
CREATE TABLE space_agent_default (
    org_id bigint, workspace_id bigint, agent_id bigint NOT NULL, version integer NOT NULL,
    PRIMARY KEY(org_id,workspace_id),
    FOREIGN KEY(org_id,workspace_id,agent_id,version) REFERENCES space_agent_publication
);
CREATE TABLE space_candidate (
    org_id bigint, workspace_id bigint, agent_id bigint, version integer,
    candidate_id bigint, candidate_version integer,
    PRIMARY KEY(org_id,workspace_id,agent_id,version,candidate_id,candidate_version),
    FOREIGN KEY(org_id,workspace_id,agent_id,version) REFERENCES space_agent_publication,
    FOREIGN KEY(org_id,workspace_id,candidate_id,candidate_version) REFERENCES space_agent_publication
);
CREATE INDEX space_candidate_target ON space_candidate(org_id,workspace_id,candidate_id,candidate_version);
CREATE TABLE space_agent_skill (
    org_id bigint, workspace_id bigint, agent_id bigint, version integer,
    package_id bigint, skill_version integer,
    PRIMARY KEY(org_id,workspace_id,agent_id,version,package_id,skill_version),
    FOREIGN KEY(org_id,workspace_id,agent_id,version) REFERENCES space_agent_publication,
    FOREIGN KEY(org_id,workspace_id,package_id,skill_version) REFERENCES space_skill
);
CREATE INDEX space_agent_skill_target ON space_agent_skill(org_id,workspace_id,package_id,skill_version);

CREATE TABLE space_agent_reference (
    scope_id bigint NOT NULL, org_id bigint NOT NULL, workspace_id bigint NOT NULL,
    agent_id bigint NOT NULL, version integer NOT NULL, resource_id bigint NOT NULL,
    PRIMARY KEY(scope_id,agent_id,version), UNIQUE(scope_id,resource_id,version),
    FOREIGN KEY(scope_id,org_id,workspace_id) REFERENCES membership(scope_id,org_id,workspace_id),
    FOREIGN KEY(org_id,workspace_id,agent_id,version) REFERENCES space_agent_publication,
    FOREIGN KEY(scope_id,resource_id,version) REFERENCES model_binding
);
CREATE INDEX space_agent_reference_source ON space_agent_reference(org_id,workspace_id,agent_id,version);
CREATE TABLE space_agent_receipt (
    scope_id bigint REFERENCES membership, key_hash digest256, request_hash digest256 NOT NULL,
    response jsonb NOT NULL, PRIMARY KEY(scope_id,key_hash)
);

DO $$
DECLARE rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['space_agent','space_agent_revision','space_agent_publication',
                         'space_candidate','space_agent_skill','space_agent_default','space_skill'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY',rel);
        EXECUTE format('CREATE POLICY admin ON %I USING (in_space(org_id,workspace_id,true))',rel);
    END LOOP;
END $$;
ALTER TABLE space_agent_reference ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON space_agent_reference FOR SELECT USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND in_space(org_id,workspace_id,false)
);
ALTER TABLE space_agent_receipt ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON space_agent_receipt USING (scope_id=nullif(current_setting('app.scope_id',true),'')::bigint);

-- Only native experts can be candidates. One level checks every dependency.
CREATE VIEW space_direct_state AS
    SELECT p.org_id,p.workspace_id,p.agent_id,p.version,d.kind,p.disabled_at,
           p.disabled_at IS NULL AND m.status='published' AND NOT EXISTS (
               SELECT FROM space_agent_skill a JOIN space_skill k ON
                  (k.org_id,k.workspace_id,k.package_id,k.version)=(a.org_id,a.workspace_id,a.package_id,a.skill_version)
               WHERE (a.org_id,a.workspace_id,a.agent_id,a.version)=(p.org_id,p.workspace_id,p.agent_id,p.version)
                 AND k.disabled_at IS NOT NULL
           ) AS available
    FROM space_agent_publication p JOIN space_agent d USING(org_id,workspace_id,agent_id)
    JOIN space_release m ON (m.org_id,m.workspace_id,m.id,m.version)=(p.org_id,p.workspace_id,p.model_id,p.model_version);
CREATE VIEW space_agent_state AS
    SELECT p.org_id,p.workspace_id,p.agent_id,p.version,p.kind,p.disabled_at,
           p.available AND NOT EXISTS (
               SELECT FROM space_candidate c JOIN space_direct_state k ON
                 (k.org_id,k.workspace_id,k.agent_id,k.version)=(c.org_id,c.workspace_id,c.candidate_id,c.candidate_version)
               WHERE (c.org_id,c.workspace_id,c.agent_id,c.version)=(p.org_id,p.workspace_id,p.agent_id,p.version)
                 AND (k.kind<>'native' OR NOT k.available)
           ) AS available
    FROM space_direct_state p;
CREATE VIEW space_agent_items WITH (security_barrier=true) AS
    SELECT p.agent_id,p.version,s.kind,p.name AS release_name,p.created_at,s.available,
           p.disabled_at IS NOT NULL AS disabled,z.agent_id IS NOT NULL AS preferred,
           r.content-'instructions'-'input_description'-'output_description' AS summary
    FROM space_agent_publication p JOIN space_agent_state s USING(org_id,workspace_id,agent_id,version)
    JOIN space_agent_revision r ON (r.org_id,r.workspace_id,r.agent_id,r.revision)=
        (p.org_id,p.workspace_id,p.agent_id,p.source_revision)
    LEFT JOIN space_agent_default z ON (z.org_id,z.workspace_id,z.agent_id,z.version)=
        (p.org_id,p.workspace_id,p.agent_id,p.version)
    WHERE in_space(p.org_id,p.workspace_id,false);

CREATE VIEW space_skill_items WITH (security_barrier=true) AS
    SELECT package_id,version,name,encode(fingerprint,'hex') AS fingerprint,skill->>'description' AS description
    FROM space_skill WHERE disabled_at IS NULL AND in_space(org_id,workspace_id,false);
CREATE FUNCTION read_space_skill(k bigint, v integer, digest text) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT skill FROM public.space_skill WHERE (package_id,version)=(k,v) AND encode(fingerprint,'hex')=digest
        AND disabled_at IS NULL AND public.in_space(org_id,workspace_id,false)
$$;
REVOKE ALL ON FUNCTION read_space_skill(bigint,integer,text) FROM PUBLIC;

-- For private drafts and trials, retain the P1 capability pin and its revocation
-- checks. The local placeholder stores no instructions, endpoint or credential.
ALTER TABLE capability_package ADD COLUMN space_pin boolean NOT NULL DEFAULT false;
CREATE POLICY private_only ON capability_package AS RESTRICTIVE USING (NOT space_pin);
CREATE FUNCTION pin_space_skill(k bigint, v integer, digest text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
BEGIN
    PERFORM FROM public.space_skill WHERE (package_id,version)=(k,v) AND encode(fingerprint,'hex')=digest
        AND disabled_at IS NULL AND public.in_space(org_id,workspace_id,false) FOR SHARE;
    IF NOT FOUND THEN RETURN; END IF;
    INSERT INTO public.capability_package(scope_id,package_id,name,draft,space_pin) OVERRIDING SYSTEM VALUE
        VALUES(sid,k,'space/'||gen_random_uuid(),'{}',true) ON CONFLICT(scope_id,package_id) DO NOTHING;
    INSERT INTO public.capability_release(scope_id,package_id,version,manifest)
        VALUES(sid,k,v,'{}') ON CONFLICT DO NOTHING;
    UPDATE public.capability_package SET active_version=v
        WHERE (scope_id,package_id)=(sid,k) AND space_pin AND active_version IS NULL;
END $$;
REVOKE ALL ON FUNCTION pin_space_skill(bigint,integer,text) FROM PUBLIC;

-- An impact report exposes only the aggregate number of private consumers.
CREATE FUNCTION space_agent_impact(k bigint, v integer) RETURNS bigint
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT count(DISTINCT (d.scope_id,d.agent_id)) FROM public.space_agent_publication a
    JOIN public.membership m USING(org_id,workspace_id)
    JOIN public.agent_draft d ON d.scope_id=m.scope_id
    JOIN public.agent_draft_revision r ON (r.scope_id,r.agent_id)=(d.scope_id,d.agent_id)
    WHERE (a.agent_id,a.version)=(k,v) AND public.in_space(a.org_id,a.workspace_id,true)
      AND (d.revision=r.revision OR EXISTS (
          SELECT FROM public.agent_publication p WHERE (p.scope_id,p.agent_id,p.source_revision)=
             (r.scope_id,r.agent_id,r.revision) AND p.disabled_at IS NULL
      ))
      AND r.content->'candidates' @> jsonb_build_array(jsonb_build_object('origin','shared','id',k::text,'version',v))
$$;
REVOKE ALL ON FUNCTION space_agent_impact(bigint,integer) FROM PUBLIC;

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
    'space_agent.disable','space_agent.skill','space_agent.disable_skill','space_agent.trial'
));

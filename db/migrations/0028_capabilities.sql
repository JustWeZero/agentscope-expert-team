CREATE TABLE capability_package (
    scope_id bigint NOT NULL REFERENCES membership,
    package_id bigint GENERATED ALWAYS AS IDENTITY,
    name text NOT NULL CHECK (length(btrim(name)) BETWEEN 1 AND 60),
    draft jsonb NOT NULL,
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    enabled boolean NOT NULL DEFAULT true,
    removed_at timestamptz,
    active_version integer,
    CHECK (removed_at IS NULL OR (NOT enabled AND active_version IS NULL)),
    CHECK (enabled OR active_version IS NULL),
    PRIMARY KEY (scope_id, package_id)
);
CREATE UNIQUE INDEX capability_package_name ON capability_package (scope_id,name)
    WHERE removed_at IS NULL;
CREATE TRIGGER fixed BEFORE UPDATE ON capability_package FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('draft','revision','enabled','removed_at','active_version');

CREATE TABLE capability_release (
    scope_id bigint,
    package_id bigint,
    version integer CHECK (version > 0),
    manifest jsonb NOT NULL,
    drifted boolean NOT NULL DEFAULT false,
    PRIMARY KEY (scope_id,package_id,version),
    FOREIGN KEY (scope_id,package_id) REFERENCES capability_package
);
CREATE TRIGGER fixed BEFORE UPDATE ON capability_release FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('drifted');
CREATE TRIGGER sealed_drift BEFORE UPDATE ON capability_release FOR EACH ROW
    WHEN (OLD.drifted) EXECUTE FUNCTION fixed_fields();
ALTER TABLE capability_package ADD FOREIGN KEY (scope_id,package_id,active_version)
    REFERENCES capability_release;

CREATE TABLE capability_tool_source (
    scope_id bigint,
    package_id bigint,
    version integer,
    name text NOT NULL,
    source_id bigint NOT NULL,
    source_version integer NOT NULL,
    PRIMARY KEY (scope_id,package_id,version,name),
    UNIQUE (scope_id,source_id,source_version),
    FOREIGN KEY (scope_id,package_id,version) REFERENCES capability_release,
    FOREIGN KEY (scope_id,source_id,source_version) REFERENCES resource_version
);
CREATE TRIGGER fixed BEFORE UPDATE ON capability_tool_source FOR EACH ROW
    EXECUTE FUNCTION fixed_fields();

CREATE FUNCTION publish_capability_source(
    member bigint, package bigint, release integer, tool_name text, fingerprint bytea
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    source bigint;
    label text := package::text || ':' || tool_name;
BEGIN
    IF member IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint
        OR octet_length(fingerprint) IS DISTINCT FROM 32
        OR NOT EXISTS (
            SELECT FROM public.capability_release r,
                        jsonb_array_elements(r.manifest->'tools') AS configured
            WHERE (r.scope_id,r.package_id,r.version)=(member,package,release)
                AND configured->'spec'->>'name'=tool_name
        ) THEN
        RAISE EXCEPTION 'unregistered capability release' USING ERRCODE='23514';
    END IF;
    INSERT INTO public.resource(scope_id,kind,name) VALUES (member,'mcp_tool',label)
        ON CONFLICT DO NOTHING;
    SELECT resource_id INTO STRICT source FROM public.resource
        WHERE scope_id=member AND kind='mcp_tool' AND name=label;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES (member,source,release,fingerprint,gen_random_uuid());
    INSERT INTO public.capability_tool_source(scope_id,package_id,version,name,source_id,source_version)
        VALUES (member,package,release,tool_name,source,release);
END
$$;
REVOKE ALL ON FUNCTION publish_capability_source(bigint,bigint,integer,text,bytea) FROM PUBLIC;

ALTER TABLE tool_call DROP CONSTRAINT tool_call_scope_id_source_id_source_version_fkey;
ALTER TABLE tool_call ADD FOREIGN KEY (scope_id,source_id,source_version) REFERENCES resource_version;

CREATE FUNCTION known_tool_source(sid bigint,rid bigint,ver integer)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT FROM public.read_source
        WHERE (scope_id,resource_id,version)=(sid,rid,ver)
    ) OR EXISTS (
        SELECT FROM public.capability_tool_source
        WHERE (scope_id,source_id,source_version)=(sid,rid,ver)
    ) OR EXISTS (
        SELECT FROM public.native_binding
        WHERE (scope_id,tool_id,tool_version)=(sid,rid,ver) AND revoked_at IS NULL
    )
$$;

CREATE FUNCTION verify_tool_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT public.known_tool_source(NEW.scope_id,NEW.source_id,NEW.source_version) THEN
        RAISE EXCEPTION 'unregistered tool source' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER source_guard BEFORE INSERT ON tool_call
    FOR EACH ROW EXECUTE FUNCTION verify_tool_source();

CREATE TABLE capability_expert_pin (
    scope_id bigint,
    expert_id bigint,
    expert_version integer,
    tool_refs jsonb NOT NULL,
    skill_refs jsonb NOT NULL,
    PRIMARY KEY (scope_id,expert_id,expert_version),
    FOREIGN KEY (scope_id,expert_id,expert_version) REFERENCES resource_version
);
CREATE TRIGGER fixed BEFORE UPDATE ON capability_expert_pin FOR EACH ROW
    EXECUTE FUNCTION fixed_fields();

CREATE TABLE capability_dispatch (
    scope_id bigint,
    task_id bigint,
    call_id nonempty,
    fingerprint digest256 NOT NULL,
    result jsonb,
    PRIMARY KEY (scope_id,task_id,call_id),
    FOREIGN KEY (scope_id,task_id,call_id) REFERENCES tool_call ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON capability_dispatch FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('result');
CREATE TRIGGER sealed_result BEFORE UPDATE ON capability_dispatch FOR EACH ROW
    WHEN (OLD.result IS NOT NULL) EXECUTE FUNCTION fixed_fields();

DO $$
DECLARE relation text;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'capability_package','capability_release','capability_tool_source',
        'capability_expert_pin','capability_dispatch'
    ] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', relation);
        EXECUTE format(
            'CREATE POLICY own_scope ON %I USING (scope_id=nullif(current_setting(''app.scope_id'',true),'''')::bigint)',
            relation
        );
    END LOOP;
END
$$;

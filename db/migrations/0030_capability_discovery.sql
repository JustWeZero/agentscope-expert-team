CREATE TABLE capability_expert_control (
    scope_id bigint,
    expert_id bigint,
    expert_version integer,
    source_id bigint NOT NULL,
    source_version integer NOT NULL,
    PRIMARY KEY (scope_id,expert_id,expert_version),
    UNIQUE (scope_id,source_id,source_version),
    FOREIGN KEY (scope_id,expert_id,expert_version) REFERENCES capability_expert_pin,
    FOREIGN KEY (scope_id,source_id,source_version) REFERENCES resource_version
);
CREATE TRIGGER fixed BEFORE UPDATE ON capability_expert_control FOR EACH ROW
    EXECUTE FUNCTION fixed_fields();
ALTER TABLE capability_expert_control ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON capability_expert_control USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
);

CREATE FUNCTION provision_capability_control(member bigint, expert bigint, release integer)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    source bigint;
    label text := expert::text || ':' || release::text;
BEGIN
    IF NOT EXISTS (
        SELECT FROM public.capability_expert_pin p
        WHERE (p.scope_id,p.expert_id,p.expert_version)=(member,expert,release)
            AND jsonb_array_length(p.tool_refs)+jsonb_array_length(p.skill_refs)>0
    ) THEN
        RETURN;
    END IF;
    INSERT INTO public.resource(scope_id,kind,name)
        VALUES (member,'capability_control',label) ON CONFLICT DO NOTHING;
    SELECT resource_id INTO STRICT source FROM public.resource
        WHERE scope_id=member AND kind='capability_control' AND name=label;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES (member,source,1,sha256('capability-discovery-v1'),gen_random_uuid())
        ON CONFLICT DO NOTHING;
    INSERT INTO public.capability_expert_control(scope_id,expert_id,expert_version,source_id,source_version)
        VALUES (member,expert,release,source,1) ON CONFLICT DO NOTHING;
END
$$;
REVOKE ALL ON FUNCTION provision_capability_control(bigint,bigint,integer) FROM PUBLIC;

CREATE FUNCTION ensure_capability_control() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    PERFORM public.provision_capability_control(NEW.scope_id,NEW.expert_id,NEW.expert_version);
    RETURN NEW;
END
$$;
CREATE TRIGGER capability_control AFTER INSERT ON capability_expert_pin FOR EACH ROW
    EXECUTE FUNCTION ensure_capability_control();
DO $$
BEGIN
    PERFORM public.provision_capability_control(scope_id,expert_id,expert_version)
    FROM public.capability_expert_pin;
END
$$;

ALTER FUNCTION known_tool_source(bigint,bigint,integer) RENAME TO known_non_discovery_tool_source;
CREATE FUNCTION known_tool_source(sid bigint,rid bigint,ver integer)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT public.known_non_discovery_tool_source(sid,rid,ver) OR EXISTS (
        SELECT FROM public.capability_expert_control
        WHERE (scope_id,source_id,source_version)=(sid,rid,ver)
    )
$$;
CREATE OR REPLACE FUNCTION verify_tool_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT public.known_tool_source(NEW.scope_id,NEW.source_id,NEW.source_version) THEN
        RAISE EXCEPTION 'unregistered tool source' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END
$$;

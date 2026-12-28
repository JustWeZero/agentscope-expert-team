ALTER TABLE capability_package
    ADD COLUMN publisher_scope_id bigint,
    ADD FOREIGN KEY (publisher_scope_id,package_id) REFERENCES capability_package(scope_id,package_id),
    ADD CHECK (publisher_scope_id IS NULL OR (publisher_scope_id<>scope_id AND NOT space_pin));
CREATE INDEX capability_publisher ON capability_package(publisher_scope_id,package_id)
    WHERE publisher_scope_id IS NOT NULL;
DROP INDEX capability_package_name;
CREATE UNIQUE INDEX capability_package_name ON capability_package(scope_id,name)
    WHERE removed_at IS NULL AND publisher_scope_id IS NULL;
CREATE POLICY manage_own_packages ON capability_package AS RESTRICTIVE FOR UPDATE
    USING (publisher_scope_id IS NULL);

CREATE FUNCTION sync_public_capabilities() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    release record;
    tool record;
    available integer;
BEGIN
    FOR release IN
        SELECT p.scope_id,p.package_id,p.name,r.version,r.manifest
        FROM public.membership me
        JOIN public.workspace w USING(org_id,workspace_id)
        JOIN public.membership owner USING(org_id,workspace_id)
        JOIN public.capability_package p ON p.scope_id=owner.scope_id
        JOIN public.capability_release r
          ON (r.scope_id,r.package_id,r.version)=(p.scope_id,p.package_id,p.active_version)
        WHERE me.scope_id=sid AND me.enabled AND w.kind='public' AND w.archived_at IS NULL
          AND owner.enabled AND owner.scope_id<>sid AND p.publisher_scope_id IS NULL
          AND NOT p.space_pin AND p.enabled AND p.removed_at IS NULL AND NOT r.drifted
          AND NOT EXISTS (
              SELECT FROM public.capability_package local
              WHERE (local.scope_id,local.package_id,local.active_version)=(sid,p.package_id,r.version)
          )
        ORDER BY p.package_id
        FOR SHARE OF me,w,owner,p,r
    LOOP
        PERFORM FROM public.capability_tool_source t
        JOIN public.resource_version v
          ON (v.scope_id,v.resource_id,v.version)=(t.scope_id,t.source_id,t.source_version)
        WHERE (t.scope_id,t.package_id,t.version)=(release.scope_id,release.package_id,release.version)
          AND v.revoked_at IS NULL FOR SHARE OF v;
        GET DIAGNOSTICS available = ROW_COUNT;
        IF available <> jsonb_array_length(release.manifest->'tools') THEN
            CONTINUE;
        END IF;
        INSERT INTO public.capability_package(scope_id,package_id,name,draft,publisher_scope_id)
            OVERRIDING SYSTEM VALUE VALUES(sid,release.package_id,release.name,'{}',release.scope_id)
            ON CONFLICT(scope_id,package_id) DO NOTHING;
        INSERT INTO public.capability_release(scope_id,package_id,version,manifest)
            VALUES(sid,release.package_id,release.version,release.manifest)
            ON CONFLICT DO NOTHING;
        IF FOUND THEN
            FOR tool IN
                SELECT t.name,v.content_hash FROM public.capability_tool_source t
                JOIN public.resource_version v
                  ON (v.scope_id,v.resource_id,v.version)=(t.scope_id,t.source_id,t.source_version)
                WHERE (t.scope_id,t.package_id,t.version)=(release.scope_id,release.package_id,release.version)
            LOOP
                PERFORM public.publish_capability_source(sid,release.package_id,release.version,tool.name,tool.content_hash);
            END LOOP;
        END IF;
        UPDATE public.capability_package SET active_version=release.version,enabled=true
            WHERE (scope_id,package_id,publisher_scope_id)=(sid,release.package_id,release.scope_id)
              AND active_version IS DISTINCT FROM release.version;
    END LOOP;
END $$;
REVOKE ALL ON FUNCTION sync_public_capabilities() FROM PUBLIC;

CREATE FUNCTION retire_public_capabilities() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF TG_TABLE_NAME='membership' THEN
        UPDATE public.capability_package SET active_version=NULL,enabled=false
            WHERE publisher_scope_id=OLD.scope_id AND active_version IS NOT NULL;
    ELSIF TG_TABLE_NAME='workspace' THEN
        UPDATE public.capability_package p SET active_version=NULL,enabled=false
            FROM public.membership m
            WHERE (m.org_id,m.workspace_id)=(OLD.org_id,OLD.workspace_id)
              AND m.scope_id=p.publisher_scope_id AND p.active_version IS NOT NULL;
    ELSIF TG_TABLE_NAME='resource_version' THEN
        UPDATE public.capability_package p SET active_version=NULL,enabled=false
            FROM public.capability_tool_source t
            WHERE (t.scope_id,t.source_id,t.source_version)=(OLD.scope_id,OLD.resource_id,OLD.version)
              AND (p.publisher_scope_id,p.package_id,p.active_version)=(t.scope_id,t.package_id,t.version);
    ELSIF TG_TABLE_NAME='capability_release' THEN
        UPDATE public.capability_package SET active_version=NULL,enabled=false
            WHERE (publisher_scope_id,package_id,active_version)=(OLD.scope_id,OLD.package_id,OLD.version);
    ELSE
        UPDATE public.capability_package SET active_version=NULL,enabled=false
            WHERE (publisher_scope_id,package_id,active_version)=(OLD.scope_id,OLD.package_id,OLD.active_version);
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION retire_public_capabilities() FROM PUBLIC;
CREATE TRIGGER retire_shared_package AFTER UPDATE OF active_version ON capability_package
    FOR EACH ROW WHEN (OLD.publisher_scope_id IS NULL AND OLD.active_version IS NOT NULL
                       AND OLD.active_version IS DISTINCT FROM NEW.active_version)
    EXECUTE FUNCTION retire_public_capabilities();
CREATE TRIGGER retire_shared_release AFTER UPDATE OF drifted ON capability_release
    FOR EACH ROW WHEN (NEW.drifted) EXECUTE FUNCTION retire_public_capabilities();
CREATE TRIGGER retire_shared_source AFTER UPDATE OF revoked_at ON resource_version
    FOR EACH ROW WHEN (NEW.revoked_at IS NOT NULL) EXECUTE FUNCTION retire_public_capabilities();
CREATE TRIGGER retire_shared_membership AFTER UPDATE OF enabled ON membership
    FOR EACH ROW WHEN (NOT NEW.enabled) EXECUTE FUNCTION retire_public_capabilities();
CREATE TRIGGER retire_shared_workspace AFTER UPDATE OF kind ON workspace
    FOR EACH ROW WHEN (OLD.kind='public' AND NEW.kind<>'public') EXECUTE FUNCTION retire_public_capabilities();

ALTER TABLE membership ADD UNIQUE (scope_id,org_id,workspace_id);

CREATE TABLE space_resource (
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    asset_id bigint GENERATED ALWAYS AS IDENTITY,
    kind text NOT NULL CHECK (kind IN ('model','agent','connection')),
    name nonempty NOT NULL,
    PRIMARY KEY (org_id,workspace_id,asset_id),
    UNIQUE (org_id,workspace_id,kind,name),
    FOREIGN KEY (org_id,workspace_id) REFERENCES workspace
);
CREATE TABLE space_release (
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    asset_id bigint NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    settings jsonb NOT NULL,
    content_hash digest256 NOT NULL,
    base nonempty NOT NULL,
    route_ref uuid UNIQUE NOT NULL,
    credential_version uuid UNIQUE NOT NULL,
    status text NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','verifying','verified','published','disabled','failed','unknown')),
    verification_started timestamptz,
    report jsonb,
    reason text,
    PRIMARY KEY (org_id,workspace_id,asset_id,version),
    FOREIGN KEY (org_id,workspace_id,asset_id) REFERENCES space_resource,
    CHECK (status NOT IN ('published','verified') OR report IS NOT NULL)
);
CREATE TRIGGER fixed BEFORE UPDATE ON space_release FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('status','verification_started','reason','report');
CREATE TRIGGER model_transition BEFORE UPDATE ON space_release FOR EACH ROW
    EXECUTE FUNCTION check_model_transition();

CREATE TABLE space_credential (
    credential_version uuid PRIMARY KEY REFERENCES space_release(credential_version),
    sealed bytea NOT NULL
);
CREATE TABLE space_reference (
    scope_id bigint NOT NULL,
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    asset_id bigint NOT NULL,
    source_version integer NOT NULL,
    resource_id bigint NOT NULL,
    version integer NOT NULL,
    PRIMARY KEY (scope_id,asset_id,source_version),
    UNIQUE (scope_id,resource_id,version),
    FOREIGN KEY (scope_id,org_id,workspace_id) REFERENCES membership(scope_id,org_id,workspace_id),
    FOREIGN KEY (org_id,workspace_id,asset_id,source_version) REFERENCES space_release,
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES resource_version
);
CREATE INDEX source_references ON space_reference(org_id,workspace_id,asset_id,source_version);

CREATE FUNCTION in_space(o bigint, w bigint, manage boolean) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.membership m JOIN public.workspace s USING(org_id,workspace_id)
        WHERE m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.org_id=o AND m.workspace_id=w AND m.enabled AND (NOT manage OR m.is_admin)
          AND s.kind<>'personal' AND s.archived_at IS NULL
    )
$$;
ALTER TABLE space_resource ENABLE ROW LEVEL SECURITY;
ALTER TABLE space_release ENABLE ROW LEVEL SECURITY;
ALTER TABLE space_credential ENABLE ROW LEVEL SECURITY;
ALTER TABLE space_reference ENABLE ROW LEVEL SECURITY;
CREATE POLICY admin_assets ON space_resource USING (in_space(org_id,workspace_id,true));
CREATE POLICY admin_releases ON space_release USING (in_space(org_id,workspace_id,true));
CREATE POLICY member_releases ON space_release FOR SELECT USING (
    status='published' AND in_space(org_id,workspace_id,false)
);
CREATE POLICY protected_secrets ON space_credential FOR INSERT WITH CHECK (
    EXISTS (SELECT FROM space_release r WHERE r.credential_version=space_credential.credential_version
            AND in_space(r.org_id,r.workspace_id,true) AND r.status='draft')
);
CREATE POLICY visible_references ON space_reference FOR SELECT USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
    OR in_space(org_id,workspace_id,true)
);

CREATE FUNCTION space_model_secret(k bigint) RETURNS bytea
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT c.sealed FROM public.space_credential c JOIN public.space_release r USING(credential_version)
    JOIN public.space_resource s USING(org_id,workspace_id,asset_id)
    WHERE r.id=k AND s.kind='model' AND r.status IN ('published','verifying')
      AND public.in_space(r.org_id,r.workspace_id,r.status<>'published')
$$;

CREATE FUNCTION space_model_impact(k bigint) RETURNS TABLE(refs bigint, pending bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH copies AS (
        SELECT x.scope_id,x.resource_id,x.version
        FROM public.space_release r JOIN public.space_reference x USING(org_id,workspace_id,asset_id)
        WHERE r.id=k AND r.version=x.source_version AND public.in_space(r.org_id,r.workspace_id,true)
    )
    SELECT (SELECT count(*) FROM copies), count(*)
    FROM copies c JOIN public.model_binding b ON (c.scope_id,c.resource_id,c.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN public.task t ON (t.scope_id,t.resource_id,t.version)=(b.scope_id,b.resource_id,b.version)
    WHERE t.state IN ('ready','running','waiting')
$$;

CREATE FUNCTION copy_space_model(k bigint, sig bytea) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    r public.space_release;
    mid bigint;
BEGIN
    SELECT x.* INTO STRICT r FROM public.space_release x JOIN public.space_resource a USING(org_id,workspace_id,asset_id)
    WHERE x.id=k AND a.kind='model' AND x.status='published' AND public.in_space(x.org_id,x.workspace_id,false)
    FOR SHARE OF x;
    PERFORM pg_advisory_xact_lock(hashtextextended('space-model:'||sid||':'||k,0));
    SELECT c.resource_id INTO mid FROM public.space_reference c
    WHERE (c.scope_id,c.asset_id,c.source_version)=(sid,r.asset_id,r.version);
    IF FOUND THEN
        RETURN mid;
    END IF;
    INSERT INTO public.resource(scope_id,kind,name) VALUES (sid,'model','space:'||r.route_ref)
        RETURNING resource_id INTO mid;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES (sid,mid,1,sig,r.route_ref);
    INSERT INTO public.space_reference VALUES (sid,r.org_id,r.workspace_id,r.asset_id,r.version,mid,1);
    RETURN mid;
END $$;

CREATE FUNCTION attach_space_model(k bigint, expert_ref uuid, expert_hash bytea) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
    mid bigint;
    aid bigint;
    capacity integer;
BEGIN
    SELECT c.resource_id,(r.settings->>'context_limit')::integer INTO STRICT mid,capacity
    FROM public.space_reference c JOIN public.space_release r USING(org_id,workspace_id,asset_id)
    WHERE c.scope_id=sid AND r.id=k AND c.source_version=r.version AND r.status='published'
      AND public.in_space(r.org_id,r.workspace_id,false) FOR SHARE OF r;
    PERFORM pg_advisory_xact_lock(hashtextextended('space-model:'||sid||':'||k,0));
    SELECT b.resource_id INTO aid FROM public.model_binding b JOIN public.resource a USING(scope_id,resource_id)
    WHERE (b.scope_id,b.model_id,b.model_version)=(sid,mid,1) AND a.name='空间验证专家 #'||k;
    IF FOUND THEN
        RETURN aid;
    END IF;
    INSERT INTO public.resource(scope_id,kind,name) VALUES (sid,'agent','空间验证专家 #'||k)
        RETURNING resource_id INTO aid;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES (sid,aid,1,expert_hash,expert_ref);
    INSERT INTO public.model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
        VALUES (sid,aid,1,expert_ref,mid,1,'live',capacity);
    RETURN aid;
END $$;

CREATE FUNCTION revoke_space_copies() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    UPDATE public.resource_version v SET revoked_at=clock_timestamp()
    FROM public.space_reference c
    WHERE (c.org_id,c.workspace_id,c.asset_id,c.source_version)=(NEW.org_id,NEW.workspace_id,NEW.asset_id,NEW.version)
      AND (v.scope_id,v.resource_id,v.version)=(c.scope_id,c.resource_id,c.version) AND v.revoked_at IS NULL;
    RETURN NEW;
END $$;
CREATE TRIGGER revoke_copies AFTER UPDATE ON space_release
    FOR EACH ROW WHEN (NEW.status='disabled') EXECUTE FUNCTION revoke_space_copies();

REVOKE ALL ON FUNCTION space_model_secret(bigint),space_model_impact(bigint),
    copy_space_model(bigint,bytea),attach_space_model(bigint,uuid,bytea),in_space(bigint,bigint,boolean) FROM PUBLIC;
ALTER TABLE management_event DROP CONSTRAINT management_event_operation_check;
ALTER TABLE management_event ADD CHECK (operation IN (
    'preferences.update','prompt.create','prompt.update','prompt.delete',
    'registration.update','registration.invite','model.create','model.verify',
    'model.verified','model.unknown','model.failed','model.publish','model.disable',
    'variable.create','variable.rotate','variable.revoke','variable.delete',
    'space_model.create','space_model.verify','space_model.verified','space_model.unknown',
    'space_model.failed','space_model.publish','space_model.disable','space_model.bind'
));

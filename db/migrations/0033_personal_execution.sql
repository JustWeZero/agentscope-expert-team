-- The runtime may reopen only the member's exact, bound, published version.
CREATE FUNCTION bound_personal_model(link uuid) RETURNS SETOF public.model_release
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT r.* FROM public.model_binding b
    JOIN public.resource_version m
      ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    JOIN public.model_release r ON (r.scope_id,r.route_ref)=(m.scope_id,m.binding_ref)
    JOIN public.membership a ON a.scope_id=b.scope_id
    JOIN public.workspace w ON (a.org_id,a.workspace_id)=(w.org_id,w.workspace_id)
    WHERE b.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND b.binding_ref=link AND b.revoked_at IS NULL AND m.revoked_at IS NULL
      AND w.kind='personal' AND w.personal_owner=a.principal_id AND a.enabled
      AND w.archived_at IS NULL AND r.status='published' AND b.context_limit=r.context_limit
$$;
REVOKE ALL ON FUNCTION bound_personal_model(uuid) FROM PUBLIC;

CREATE FUNCTION pin_personal_model() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    current_model public.model_release;
BEGIN
    SELECT r.* INTO current_model FROM public.resource_version v
    JOIN public.model_release r ON r.route_ref=v.binding_ref
    WHERE (v.scope_id,v.resource_id,v.version)=(NEW.scope_id,NEW.model_id,NEW.model_version)
    FOR SHARE OF r;
    IF FOUND AND (current_model.status<>'published' OR current_model.scope_id<>NEW.scope_id
       OR current_model.context_limit IS DISTINCT FROM NEW.context_limit OR NEW.mode<>'live') THEN
        RAISE EXCEPTION 'invalid personal model binding' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER pin_model_release BEFORE INSERT ON model_binding
    FOR EACH ROW EXECUTE FUNCTION pin_personal_model();

CREATE FUNCTION revoke_personal_model() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    UPDATE public.resource_version v SET revoked_at=clock_timestamp()
    FROM public.resource a WHERE (a.scope_id,a.resource_id)=(v.scope_id,v.resource_id)
      AND a.kind='model' AND v.scope_id=NEW.scope_id AND v.binding_ref=NEW.route_ref
      AND v.revoked_at IS NULL;
    RETURN NEW;
END $$;
CREATE TRIGGER revoke_personal_release AFTER UPDATE ON model_release
    FOR EACH ROW WHEN (NEW.status='disabled') EXECUTE FUNCTION revoke_personal_model();

-- Only the verified deployment identity is compared. Never export model credentials or addresses.
CREATE FUNCTION bound_image_target(sid bigint, rid bigint, edition integer) RETURNS bytea
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    route uuid;
    source bigint;
    delegated boolean;
    model_id bigint;
    model_version integer;
    fingerprint bytea;
BEGIN
    SELECT m.binding_ref,b.scope_id,x.scope_id IS NOT NULL,b.model_id,b.model_version
      INTO route,source,delegated,model_id,model_version
    FROM public.model_binding b
    JOIN public.membership u USING(scope_id)
    JOIN public.workspace w USING(org_id,workspace_id)
    JOIN public.resource a USING(scope_id,resource_id)
    JOIN public.resource_version e USING(scope_id,resource_id,version,binding_ref)
    JOIN public.resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    LEFT JOIN public.preset_receiver x ON (x.scope_id,x.resource_id,x.version)=(b.scope_id,b.resource_id,b.version)
    WHERE sid=nullif(current_setting('app.scope_id',true),'')::bigint
      AND (b.scope_id,b.resource_id,b.version)=(sid,rid,edition) AND u.enabled AND w.archived_at IS NULL
      AND a.kind='agent' AND b.mode='live'
      AND a.trial_id IS NOT DISTINCT FROM nullif(current_setting('app.trial_id',true),'')::bigint
      AND b.revoked_at IS NULL AND e.revoked_at IS NULL AND m.revoked_at IS NULL;
    IF NOT FOUND THEN RETURN NULL; END IF;

    IF delegated THEN
        SELECT d.route_ref,d.source_scope INTO route,source
        FROM public.received_preset d
        WHERE (d.scope_id,d.resource_id,d.version)=(sid,rid,edition) AND d.available;
        IF NOT FOUND THEN RETURN NULL; END IF;
    END IF;
    SELECT sha256(convert_to(r.provider||chr(31)||r.base||chr(31)||r.model,'UTF8')) INTO fingerprint
    FROM public.model_release r WHERE (r.scope_id,r.route_ref)=(source,route)
      AND r.status='published' AND r.report->'images'='true'::jsonb;
    IF FOUND OR delegated THEN RETURN fingerprint; END IF;

    SELECT sha256(convert_to((r.settings->>'provider')||chr(31)||r.base||chr(31)||(r.settings->>'model'),'UTF8'))
      INTO fingerprint
    FROM public.space_reference c JOIN public.space_release r
      ON (c.org_id,c.workspace_id,c.asset_id,c.source_version)=(r.org_id,r.workspace_id,r.asset_id,r.version)
    WHERE (c.scope_id,c.resource_id,c.version)=(sid,model_id,model_version) AND r.route_ref=route
      AND r.status='published' AND r.report->'images'='true'::jsonb;
    RETURN fingerprint;
END $$;
REVOKE ALL ON FUNCTION bound_image_target(bigint,bigint,integer) FROM PUBLIC;

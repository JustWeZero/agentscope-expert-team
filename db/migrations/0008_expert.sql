-- Only the platform may attach content to a task event.
DROP INDEX lease_events;
CREATE UNIQUE INDEX lease_events ON event (scope_id, task_id, attempt_no, kind, lease_epoch)
    WHERE lease_epoch IS NOT NULL AND kind NOT IN ('step.completed','expert.delta');

CREATE TABLE expert_output (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    event_id bigint,
    body text,
    failure text,
    PRIMARY KEY (scope_id,task_id,attempt_no,event_id),
    FOREIGN KEY (scope_id,task_id,attempt_no,event_id) REFERENCES event ON DELETE CASCADE,
    CHECK ((body IS NULL) <> (failure IS NULL)),
    CHECK (octet_length(body) BETWEEN 1 AND 128000),
    CHECK (failure IN ('model_unavailable','model_unknown','model_incomplete','storage_unavailable',
                       'sandbox_unavailable','invalid_candidate','tool_denied','authorization_changed'))
);
ALTER TABLE expert_output ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON expert_output USING
    (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON expert_output FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE VIEW preset_release WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,a.name,
           b.revoked_at IS NULL AND v.revoked_at IS NULL AND m.revoked_at IS NULL AS available
    FROM model_binding b
    JOIN membership u USING(scope_id)
    JOIN resource a USING(scope_id,resource_id)
    JOIN resource_version v USING(scope_id,resource_id,version,binding_ref)
    JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    WHERE u.enabled AND a.kind='agent'
      AND b.scope_id=nullif(current_setting('app.scope_id', true),'')::bigint;

ALTER TABLE executor ADD COLUMN agent_ready boolean NOT NULL DEFAULT false
    CHECK (NOT agent_ready OR isolation='sandbox');

CREATE FUNCTION matching_executor(r bigint, vno integer) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM public.membership m JOIN public.queue_policy p USING(org_id,workspace_id)
        JOIN public.executor x USING(isolation)
        WHERE m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND m.enabled AND p.enabled AND x.v=1 AND x.capability='direct'
          AND x.expires_at>clock_timestamp() AND x.agent_ready=EXISTS (
              SELECT FROM public.model_binding b
              WHERE b.scope_id=m.scope_id AND b.resource_id=r AND b.version=vno
          )
    )
$$;
REVOKE ALL ON FUNCTION matching_executor(bigint,integer) FROM PUBLIC;

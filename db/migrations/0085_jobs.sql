CREATE TABLE external_job (
    job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope_id bigint NOT NULL, root_id bigint NOT NULL, task_id bigint NOT NULL,
    revision_no integer NOT NULL, attempt_no integer NOT NULL,
    call_path nonempty NOT NULL DEFAULT 'root', reply_id nonempty NOT NULL, call_id nonempty NOT NULL,
    operation_id bigint NOT NULL UNIQUE REFERENCES intent(operation_id) ON DELETE CASCADE,
    connection_id bigint NOT NULL, connection_version integer NOT NULL, ref jsonb NOT NULL,
    credential_id bigint NOT NULL, credential_version integer NOT NULL,
    subject nonempty NOT NULL, endpoint_fingerprint nonempty NOT NULL,
    arguments bytea NOT NULL, receipt bytea, receipt_id uuid UNIQUE, remote_id jsonb,
    state text NOT NULL DEFAULT 'prepared' CHECK (state IN
        ('prepared','sending','unknown','accepted','running','succeeded','failed','remote_cancelled','timed_out','stopped')),
    observation bytea, result_version integer NOT NULL DEFAULT 1, read_at timestamptz, error text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    accepted_at timestamptz, observed_at timestamptz, completed_at timestamptz,
    deadline_at timestamptz, next_poll_at timestamptz, poll_token uuid, poll_until timestamptz,
    poll_count integer NOT NULL DEFAULT 0, failures integer NOT NULL DEFAULT 0,
    callback_seq bigint NOT NULL DEFAULT 0, hint_remote_id jsonb, hint_seq bigint NOT NULL DEFAULT 0,
    result_expires_at timestamptz, prefetch_after timestamptz,
    cancel_state text, cancel_receipt bytea, delivered_at timestamptz,
    UNIQUE(scope_id,job_id),
    UNIQUE(scope_id,task_id,revision_no,call_path,reply_id,call_id),
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE,
    FOREIGN KEY(scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE,
    FOREIGN KEY(connection_id,connection_version) REFERENCES mcp_publication,
    FOREIGN KEY(credential_id,credential_version) REFERENCES mcp_credential,
    CHECK (remote_id IS NULL OR jsonb_typeof(remote_id) IN ('string','number')),
    CHECK (state NOT IN ('accepted','running','succeeded') OR
           (receipt IS NOT NULL AND receipt_id IS NOT NULL AND remote_id IS NOT NULL AND accepted_at IS NOT NULL))
);
CREATE INDEX job_by_root ON external_job(scope_id,root_id,revision_no);
CREATE INDEX job_due ON external_job(next_poll_at,deadline_at) WHERE state IN ('accepted','running');
CREATE TRIGGER fixed BEFORE UPDATE ON external_job FOR EACH ROW EXECUTE FUNCTION fixed_fields(
    'state','receipt','receipt_id','remote_id','observation','result_version','read_at','error',
    'accepted_at','observed_at','completed_at','deadline_at','next_poll_at','poll_token','poll_until',
    'result_expires_at','prefetch_after','poll_count','failures','callback_seq','hint_remote_id','hint_seq','cancel_state','cancel_receipt','delivered_at');

CREATE FUNCTION guard_external_job() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.receipt IS NOT NULL AND (OLD.receipt,OLD.receipt_id,OLD.remote_id,OLD.accepted_at)
       IS DISTINCT FROM (NEW.receipt,NEW.receipt_id,NEW.remote_id,NEW.accepted_at)
       OR OLD.state IN ('succeeded','failed','remote_cancelled','timed_out','stopped') AND NEW.state<>OLD.state
       OR OLD.state IN ('accepted','running') AND NEW.state IN ('prepared','sending','unknown')
       OR OLD.state IN ('sending','unknown') AND NEW.state='prepared'
       OR NEW.callback_seq<OLD.callback_seq THEN
        RAISE EXCEPTION 'invalid job transition' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER monotone BEFORE UPDATE ON external_job FOR EACH ROW EXECUTE FUNCTION guard_external_job();

CREATE TABLE job_read_grant (
    scope_id bigint, job_id uuid, sealed bytea NOT NULL, expires_at timestamptz NOT NULL,
    revoked_at timestamptz, PRIMARY KEY(scope_id,job_id),
    FOREIGN KEY(scope_id,job_id) REFERENCES external_job(scope_id,job_id) ON DELETE CASCADE
);
CREATE TABLE job_result_cache (
    scope_id bigint, job_id uuid, version integer, sealed bytea NOT NULL, read_at timestamptz,
    PRIMARY KEY(scope_id,job_id,version),
    FOREIGN KEY(scope_id,job_id) REFERENCES external_job(scope_id,job_id) ON DELETE CASCADE
);
ALTER TABLE external_job ENABLE ROW LEVEL SECURITY;
ALTER TABLE job_read_grant ENABLE ROW LEVEL SECURITY;
ALTER TABLE job_result_cache ENABLE ROW LEVEL SECURITY;
CREATE POLICY owner ON external_job USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
    AND trial_task_visible(scope_id,task_id) AND scope_id IN (SELECT scope_id FROM membership WHERE enabled)
);
CREATE POLICY owner ON job_read_grant USING (job_id IN (SELECT job_id FROM external_job));
CREATE POLICY owner ON job_result_cache USING (job_id IN (SELECT job_id FROM external_job));

CREATE TABLE job_connector (connection_id bigint PRIMARY KEY, last_started timestamptz, blocked_until timestamptz);
CREATE TABLE job_rotation (singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), last_workspace bigint);
INSERT INTO job_rotation DEFAULT VALUES;

CREATE VIEW job_poll_candidates WITH (security_barrier=true) AS
    SELECT job_id,scope_id,org_id,workspace_id,principal_id,connection_id,deadline_at,next_poll_at,poll_until
    FROM external_job j JOIN membership USING(scope_id)
    WHERE enabled AND j.state IN ('accepted','running');

CREATE FUNCTION job_callback_target(oid bigint,cid bigint,ver integer)
RETURNS TABLE(scope_id bigint,org_id bigint,workspace_id bigint,principal_id bigint,job_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT m.scope_id,m.org_id,m.workspace_id,m.principal_id,j.job_id
    FROM public.external_job j JOIN public.membership m USING(scope_id)
    WHERE (j.operation_id,j.connection_id,j.connection_version)=(oid,cid,ver) AND m.enabled
$$;
REVOKE ALL ON FUNCTION job_callback_target(bigint,bigint,integer) FROM PUBLIC;

CREATE FUNCTION issue_job_intent(sid bigint,tid bigint,ref jsonb,bkey uuid,digest bytea) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE t public.task; p public.mcp_publication; pin bigint; oid bigint;
BEGIN
    t := public.lock_execution(sid,tid);
    IF t.task_id IS NULL OR NOT public.trial_task_visible(sid,tid)
       OR sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint
       OR NOT EXISTS (
           SELECT FROM public.frozen_agent a JOIN public.task_tool_policy q USING(scope_id,resource_id,version)
           WHERE (a.scope_id,a.resource_id,a.version)=(sid,t.resource_id,t.version)
             AND a.kind='native' AND a.available AND a.definition::jsonb->'job_connection'=ref
             AND a.native_refs ? 'start_job' AND q.admitted AND NOT q.read_only
             AND (q.task_id,q.revision_no,q.attempt_no)=(tid,t.revision_no,t.attempt_no)
             AND (q.allowed_tools IS NULL OR 'start_job'=ANY(q.allowed_tools))
       ) THEN RAISE NO_DATA_FOUND; END IF;
    SELECT * INTO STRICT p FROM public.mcp_publication c
      WHERE (c.connection_id,c.version)=((ref->>'id')::bigint,(ref->>'version')::integer)
        AND c.report->'tools'->(ref->>'tool')->>'fingerprint'=ref->>'fingerprint'
        AND c.report->'tools'->(ref->>'tool')->>'read_only'='false'
        AND EXISTS (SELECT FROM jsonb_array_elements(c.draft->'capabilities') a
                    WHERE a->>'tool'=ref->>'tool' AND a->>'query' IS NOT NULL)
        AND public.lock_mcp_publication(c.connection_id,c.version);
    SELECT operation_id INTO oid FROM public.intent WHERE scope_id=sid AND business_key=bkey;
    IF FOUND THEN
        PERFORM FROM public.intent WHERE operation_id=oid AND task_id=tid AND request_hash=digest AND revoked_at IS NULL;
        IF NOT FOUND THEN RAISE NO_DATA_FOUND; END IF;
        RETURN oid;
    END IF;
    INSERT INTO public.resource(scope_id,kind,name) VALUES(sid,'connection','mcp/'||p.connection_id)
        ON CONFLICT DO NOTHING;
    SELECT resource_id INTO STRICT pin FROM public.resource
        WHERE (scope_id,kind,name)=(sid,'connection','mcp/'||p.connection_id) FOR UPDATE;
    INSERT INTO public.resource_version(scope_id,resource_id,version,content_hash,binding_ref)
        VALUES(sid,pin,p.version,sha256(convert_to(p.report::text,'UTF8')),gen_random_uuid())
        ON CONFLICT DO NOTHING;
    INSERT INTO public.intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
        remote_identity_version,credential_version,query_ref)
        VALUES(sid,tid,bkey,digest,pin,p.version,
            left(encode(sha256(convert_to(jsonb_build_array(p.report->'subject',
                p.report->'endpoint_fingerprint',ref->'tool')::text,'UTF8')),'hex'),32)::uuid,
            left(encode(sha256(convert_to(jsonb_build_array(p.draft->'credential_id',
                p.draft->'credential_version')::text,'UTF8')),'hex'),32)::uuid,gen_random_uuid())
        RETURNING operation_id INTO oid;
    RETURN oid;
END $$;
REVOKE ALL ON FUNCTION issue_job_intent(bigint,bigint,jsonb,uuid,bytea) FROM PUBLIC;

CREATE FUNCTION job_observation(jid uuid,observed text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    UPDATE public.operation o SET
        observation=CASE WHEN observed IN ('stopped','timed_out') THEN o.observation ELSE observed END,
        receipt_ref=CASE WHEN observed IN ('stopped','timed_out') THEN NULL ELSE gen_random_uuid() END,
        tracking=CASE WHEN observed IN ('stopped','timed_out') THEN 'stopped' ELSE o.tracking END
    FROM public.external_job j WHERE j.job_id=jid AND j.state=observed
      AND j.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND (o.operation_id,o.scope_id,o.task_id)=(j.operation_id,j.scope_id,j.task_id)
      AND o.observation='accepted' AND observed IN ('succeeded','failed','remote_cancelled','timed_out','stopped')
$$;
REVOKE ALL ON FUNCTION job_observation(uuid,text) FROM PUBLIC;

CREATE FUNCTION job_result_allowed(jid uuid) RETURNS boolean
LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT EXISTS (
        SELECT FROM public.external_job j
        JOIN public.task_tool_policy q USING(scope_id,task_id,root_id,revision_no)
        JOIN public.intent i USING(scope_id,task_id,operation_id)
        LEFT JOIN public.frozen_agent a ON (a.scope_id,a.resource_id,a.version)=(q.scope_id,q.resource_id,q.version)
        WHERE j.job_id=jid
          AND j.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
          AND public.trial_task_visible(j.scope_id,j.task_id)
          AND i.revoked_at IS NULL AND q.admitted AND NOT q.read_only
          AND ((a.kind='native' AND a.available AND a.definition::jsonb->'job_connection'=j.ref
          AND a.native_refs ?& ARRAY['start_job','read_job']
          AND (q.allowed_tools IS NULL OR ARRAY['start_job','read_job'] <@ q.allowed_tools)
          AND (j.call_path='root' OR (
              a.native_refs ? 'start_job_child'
              AND a.native_refs ? 'read_job_child' AND (q.allowed_tools IS NULL OR ARRAY['start_job_child','read_job_child'] <@ q.allowed_tools)))
          ) OR EXISTS (
              SELECT FROM public.mcp_trace h JOIN public.mcp_expert x USING(scope_id,resource_id,version)
              WHERE (h.scope_id,h.task_id,h.root_id,h.revision_no,h.operation_id)=
                    (j.scope_id,j.task_id,j.root_id,j.revision_no,j.operation_id)
                AND h.ref=j.ref AND x.ref=j.ref AND NOT x.simulated
                AND (q.allowed_tools IS NULL OR j.ref->>'tool'=ANY(q.allowed_tools))
          ))
          AND public.lock_mcp_publication(j.connection_id,j.connection_version)
    )
$$;

CREATE FUNCTION job_grant_target(jid uuid)
RETURNS TABLE(scope_id bigint,org_id bigint,workspace_id bigint,principal_id bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT m.scope_id,m.org_id,m.workspace_id,m.principal_id
    FROM public.external_job j JOIN public.membership m USING(scope_id)
    JOIN public.mcp_publication p
      ON (p.connection_id,p.version,p.org_id,p.workspace_id)=
         (j.connection_id,j.connection_version,m.org_id,m.workspace_id)
    WHERE j.job_id=jid AND m.enabled
      AND EXISTS (
          SELECT FROM public.root_task r JOIN public.conversation c USING(scope_id,conversation_id)
          WHERE (r.scope_id,r.root_id)=(j.scope_id,j.root_id) AND c.trial_id IS NULL)
      AND ((p.scope_id=m.scope_id AND m.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint)
          OR (p.scope_id IS NULL AND public.in_space(m.org_id,m.workspace_id,true)))
$$;

REVOKE ALL ON FUNCTION job_result_allowed(uuid),job_grant_target(uuid) FROM PUBLIC;

CREATE OR REPLACE FUNCTION mcp_impact(k bigint,v integer) RETURNS TABLE(personal bigint,shared bigint,definitions text[])
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH target AS (
        SELECT p.org_id,p.workspace_id,p.scope_id,
            jsonb_build_object('origin',CASE WHEN p.scope_id IS NULL THEN 'shared' ELSE 'personal' END,
                'id',k::text,'version',v) AS ref
        FROM public.mcp_publication p WHERE (p.connection_id,p.version)=(k,v)
          AND (p.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
              OR (p.scope_id IS NULL AND public.in_space(p.org_id,p.workspace_id,true)))
    ), revisions AS (
        SELECT d.scope_id,d.agent_id,NULL::text AS name,r.content,a.version,d.revision=r.revision AS current_revision
        FROM public.agent_draft_revision r JOIN public.agent_draft d USING(scope_id,agent_id)
        JOIN public.membership m USING(scope_id)
        JOIN target t ON (m.org_id,m.workspace_id)=(t.org_id,t.workspace_id)
        LEFT JOIN public.agent_publication a ON (a.scope_id,a.agent_id,a.source_revision)=
            (r.scope_id,r.agent_id,r.revision) AND a.disabled_at IS NULL
        WHERE (t.scope_id IS NULL OR t.scope_id=d.scope_id) AND NOT d.space_trial
        UNION ALL
        SELECT NULL,d.agent_id,d.name,r.content,a.version,d.revision=r.revision
        FROM public.space_agent_revision r JOIN public.space_agent d USING(org_id,workspace_id,agent_id)
        JOIN target t ON (r.org_id,r.workspace_id)=(t.org_id,t.workspace_id) AND t.scope_id IS NULL
        LEFT JOIN public.space_agent_publication a ON (a.org_id,a.workspace_id,a.agent_id,a.source_revision)=
            (r.org_id,r.workspace_id,r.agent_id,r.revision) AND a.disabled_at IS NULL
    ), workers AS (
        SELECT r.scope_id,jsonb_build_object('origin',CASE WHEN r.scope_id IS NULL THEN 'shared' ELSE 'personal' END,
               'id',r.agent_id::text,'version',r.version) AS candidate
        FROM revisions r CROSS JOIN target t WHERE r.version IS NOT NULL AND (r.content->'connection' @> t.ref OR r.content->'job_connection' @> t.ref)
    ), affected AS (
        SELECT DISTINCT r.scope_id,r.agent_id,r.name FROM revisions r CROSS JOIN target t
        WHERE (r.current_revision OR r.version IS NOT NULL)
          AND ((r.content->'connection' @> t.ref OR r.content->'job_connection' @> t.ref) OR EXISTS (
              SELECT FROM workers w WHERE (w.scope_id IS NULL OR w.scope_id=r.scope_id)
                AND r.content->'candidates' @> jsonb_build_array(w.candidate)))
    )
    SELECT count(*) FILTER (WHERE scope_id IS NOT NULL),count(*) FILTER (WHERE scope_id IS NULL),
           coalesce(array_agg(DISTINCT name::text ORDER BY name::text) FILTER (WHERE scope_id IS NULL),'{}')
    FROM affected
$$;

CREATE INDEX job_expiring ON external_job(prefetch_after) WHERE prefetch_after IS NOT NULL;
CREATE VIEW job_prefetch_candidates WITH (security_barrier=true) AS
    SELECT j.job_id,m.scope_id,m.org_id,m.workspace_id,m.principal_id,j.prefetch_after
    FROM external_job j JOIN membership m USING(scope_id)
    WHERE m.enabled AND j.state='succeeded' AND j.prefetch_after<=statement_timestamp()
      AND j.result_expires_at>statement_timestamp()
      AND NOT EXISTS (SELECT FROM job_result_cache c WHERE (c.scope_id,c.job_id,c.version)=
          (j.scope_id,j.job_id,j.result_version));

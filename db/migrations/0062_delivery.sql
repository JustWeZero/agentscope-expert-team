CREATE FUNCTION published_source_available(sid bigint, rid bigint, v integer) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,public,pg_temp SET app.trial_id='' AS $$
    SELECT EXISTS (SELECT FROM public.preset_release p
        WHERE (p.scope_id,p.resource_id,p.version)=(sid,rid,v) AND p.available)
$$;

REVOKE ALL ON FUNCTION published_source_available(bigint,bigint,integer) FROM PUBLIC;

-- One immutable disposition per goal revision, in the final lease transaction.
CREATE TABLE team_delivery (
    scope_id bigint,
    root_id bigint,
    revision_no integer,
    task_id bigint NOT NULL,
    attempt_no integer NOT NULL,
    state text NOT NULL CHECK(state IN ('done','partial','failed')),
    requirements jsonb NOT NULL CHECK(jsonb_typeof(requirements)='array'),
    sources jsonb NOT NULL CHECK(jsonb_typeof(sources)='array'),
    final_ref jsonb,
    PRIMARY KEY(scope_id,root_id,revision_no),
    FOREIGN KEY(scope_id,root_id,revision_no,task_id) REFERENCES task(scope_id,root_id,revision_no,task_id) ON DELETE CASCADE,
    FOREIGN KEY(scope_id,task_id,attempt_no) REFERENCES attempt ON DELETE CASCADE,
    CHECK ((state='failed')=(final_ref IS NULL)),
    CHECK ((state='done')=(requirements='[]'::jsonb))
);
ALTER TABLE team_delivery ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON team_delivery USING (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE TRIGGER fixed BEFORE UPDATE ON team_delivery FOR EACH ROW EXECUTE FUNCTION fixed_fields();

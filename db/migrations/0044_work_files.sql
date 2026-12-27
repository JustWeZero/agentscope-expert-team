-- A path never grants access. Every reference is anchored to a task revision and scope.
CREATE TABLE work_file (
    scope_id bigint,
    root_id bigint,
    revision_no integer NOT NULL,
    file_id bigint GENERATED ALWAYS AS IDENTITY,
    name nonempty NOT NULL CHECK(length(name)<=160),
    mime text NOT NULL CHECK(mime IN ('text/plain','text/markdown','image/png','image/jpeg')),
    input_id bigint,
    version integer NOT NULL DEFAULT 1 CHECK(version>0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deleted_at timestamptz,
    PRIMARY KEY (scope_id,root_id,file_id),
    UNIQUE (scope_id,input_id),
    FOREIGN KEY (scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE
);
CREATE INDEX work_files_recent ON work_file(scope_id,updated_at DESC,file_id DESC);
CREATE TABLE work_version (
    scope_id bigint,
    root_id bigint,
    file_id bigint,
    version integer CHECK(version>0),
    base_version integer CHECK(base_version>0 AND base_version<version),
    conflict boolean NOT NULL DEFAULT false,
    merged_into integer CHECK(merged_into IS NULL OR (conflict AND merged_into>version)),
    object_key text NOT NULL UNIQUE CHECK(object_key ~ '^inputs/v1/[0-9a-f]{32}$'),
    digest digest256 NOT NULL,
    size_bytes integer NOT NULL CHECK(size_bytes BETWEEN 0 AND 4194304),
    from_input boolean NOT NULL DEFAULT false,
    writer_task bigint,
    call_id nonempty,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope_id,root_id,file_id,version),
    UNIQUE (scope_id,writer_task,call_id),
    CHECK((writer_task IS NULL)=(call_id IS NULL)),
    CHECK((version=1)=(base_version IS NULL)),
    CHECK(NOT from_input OR (version=1 AND NOT conflict AND writer_task IS NULL)),
    FOREIGN KEY (scope_id,root_id,file_id) REFERENCES work_file ON DELETE CASCADE,
    FOREIGN KEY (scope_id,root_id,file_id,base_version) REFERENCES work_version,
    FOREIGN KEY (scope_id,root_id,file_id,merged_into) REFERENCES work_version
);
ALTER TABLE work_file ADD CONSTRAINT published_version
    FOREIGN KEY (scope_id,root_id,file_id,version) REFERENCES work_version DEFERRABLE INITIALLY DEFERRED;
CREATE TRIGGER fixed BEFORE UPDATE ON work_file FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('updated_at','deleted_at','version');
CREATE TRIGGER fixed BEFORE UPDATE ON work_version FOR EACH ROW EXECUTE FUNCTION fixed_fields('merged_into');
CREATE TRIGGER dispose AFTER DELETE ON work_version FOR EACH ROW
    WHEN (NOT OLD.from_input) EXECUTE FUNCTION enqueue_disposal();

-- Version one reuses the original immutable upload and its single disposal owner.
CREATE FUNCTION import_inputs(sid bigint,did bigint) RETURNS void LANGUAGE sql
SECURITY DEFINER SET search_path=pg_catalog AS $$
    WITH originals AS (
        SELECT d.scope_id,d.root_id,d.revision_no,f.file_id,f.name,f.mime,f.object_key,f.digest,f.size_bytes
        FROM public.input_draft d JOIN public.input_file f USING(scope_id,draft_id)
        WHERE d.root_id IS NOT NULL AND f.ordinal IS NOT NULL
          AND (sid IS NULL OR (d.scope_id,d.draft_id)=(sid,did)) ORDER BY f.ordinal
    ), added AS (
        INSERT INTO public.work_file(scope_id,root_id,revision_no,name,mime,input_id)
            SELECT scope_id,root_id,revision_no,name,mime,file_id FROM originals
        ON CONFLICT(scope_id,input_id) DO NOTHING RETURNING scope_id,root_id,file_id,input_id
    )
    INSERT INTO public.work_version(scope_id,root_id,file_id,version,object_key,digest,size_bytes,from_input)
        SELECT a.scope_id,a.root_id,a.file_id,1,f.object_key,f.digest,f.size_bytes,true FROM added a
        JOIN originals f ON (a.scope_id,a.input_id)=(f.scope_id,f.file_id)
$$;
SELECT import_inputs(NULL,NULL);
CREATE FUNCTION attach_inputs() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    PERFORM public.import_inputs(NEW.scope_id,NEW.draft_id);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION import_inputs(bigint,bigint),attach_inputs() FROM PUBLIC;
CREATE TRIGGER work_inputs AFTER UPDATE OF root_id ON input_draft
    FOR EACH ROW WHEN (NEW.root_id IS NOT NULL) EXECUTE FUNCTION attach_inputs();

CREATE TABLE work_access (
    scope_id bigint,
    root_id bigint NOT NULL,
    file_id bigint NOT NULL,
    version integer NOT NULL,
    task_id bigint,
    call_id nonempty,
    PRIMARY KEY(scope_id,task_id,call_id),
    FOREIGN KEY(scope_id,root_id,file_id,version) REFERENCES work_version ON DELETE CASCADE,
    FOREIGN KEY(scope_id,task_id,call_id) REFERENCES tool_call ON DELETE CASCADE
);

ALTER TABLE work_file ENABLE ROW LEVEL SECURITY;
ALTER TABLE work_version ENABLE ROW LEVEL SECURITY;
ALTER TABLE work_access ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON work_file USING (
    scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND EXISTS (
        SELECT FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
        JOIN membership u USING(scope_id) WHERE u.enabled AND c.trial_id IS NULL
        AND (r.scope_id,r.root_id)=(work_file.scope_id,work_file.root_id)
    )
);
CREATE POLICY own ON work_version USING (EXISTS (
    SELECT FROM work_file f WHERE (f.scope_id,f.root_id,f.file_id)=
        (work_version.scope_id,work_version.root_id,work_version.file_id)
));
CREATE POLICY own ON work_access USING (EXISTS (
    SELECT FROM work_file f WHERE (f.scope_id,f.root_id,f.file_id)=
        (work_access.scope_id,work_access.root_id,work_access.file_id)
));

-- Preserve the public display name and the exact sender. Never reveal a user's
-- credential, URL, tool arguments or object-store key in the delivery list.
CREATE VIEW work_recipients WITH (security_barrier=true) AS
    SELECT f.scope_id,f.root_id,f.file_id,1 AS version,t.task_id,'model' AS recipient
    FROM work_file f JOIN task t USING(scope_id,root_id,revision_no)
    WHERE f.input_id IS NOT NULL AND f.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint
      AND EXISTS (
          SELECT FROM model_call m WHERE (m.scope_id,m.task_id)=(t.scope_id,t.task_id)
            AND m.mode='live' AND m.purpose<>'summary'
            AND (m.provider_request_id IS NOT NULL OR m.outcome='completed')
      )
    UNION
    SELECT w.scope_id,w.root_id,w.file_id,w.version,w.task_id,
           CASE WHEN m.provider_request_id IS NOT NULL OR m.outcome='completed' THEN 'model' ELSE 'agent' END
    FROM work_access w JOIN tool_call c USING(scope_id,task_id,call_id)
    LEFT JOIN model_call m ON (m.scope_id,m.task_id,m.request_id)=(c.scope_id,c.task_id,c.consumed_by)
        AND m.mode='live'
    WHERE w.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

CREATE VIEW work_authors WITH (security_barrier=true) AS
    SELECT t.scope_id,t.root_id,t.revision_no,t.task_id,p.name AS author,
        n.revoked_at IS NULL AND v.revoked_at IS NULL AND n.tool_id IS NOT NULL AS editable
    FROM task t JOIN preset_release p USING(scope_id,resource_id,version)
    LEFT JOIN native_binding n ON (n.scope_id,n.resource_id,n.version,n.name)=
        (t.scope_id,t.resource_id,t.version,'file_edit')
    LEFT JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=(n.scope_id,n.tool_id,n.tool_version)
    WHERE t.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint AND p.available;

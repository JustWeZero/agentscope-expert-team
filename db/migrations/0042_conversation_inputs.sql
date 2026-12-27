ALTER TABLE conversation ADD COLUMN entry_mode text NOT NULL DEFAULT 'chat'
    CHECK (entry_mode IN ('chat','supervisor','mention','once'));

CREATE OR REPLACE VIEW base_preset_release WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,coalesce(f.name,a.name)::nonempty AS name,
           b.revoked_at IS NULL AND v.revoked_at IS NULL AND m.revoked_at IS NULL
              AND coalesce(f.available,true) AS available
    FROM model_binding b
    JOIN membership u USING(scope_id)
    JOIN resource a USING(scope_id,resource_id)
    JOIN resource_version v USING(scope_id,resource_id,version,binding_ref)
    JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
    LEFT JOIN frozen_agent f ON (f.scope_id,f.resource_id,f.version)=(b.scope_id,b.resource_id,b.version)
    WHERE u.enabled AND a.kind='agent' AND trial_domain(a.trial_id)
      AND b.scope_id=nullif(current_setting('app.scope_id', true),'')::bigint;

CREATE OR REPLACE VIEW preset_release WITH (security_barrier=true) AS
    SELECT p.scope_id,p.resource_id,p.version,coalesce(d.name,p.name)::nonempty AS name,
           p.available AND (x.resource_id IS NULL OR d.available IS TRUE) AS available
    FROM base_preset_release p
    LEFT JOIN preset_receiver x USING(scope_id,resource_id,version)
    LEFT JOIN received_status() d USING(scope_id,resource_id,version);

CREATE VIEW chat_target WITH (security_barrier=true) AS
    SELECT b.scope_id,b.resource_id,b.version,b.name,c.context_limit,
           coalesce(d.kind,x.kind,'native') AS kind,coalesce(d.is_default,false) AS preferred,
           p.agent_id, r.content, x.builtins
    FROM preset_release b LEFT JOIN context_capacity c USING(scope_id,resource_id,version)
    LEFT JOIN agent_publication p USING(scope_id,resource_id,version)
    LEFT JOIN agent_draft d ON (d.scope_id,d.agent_id)=(p.scope_id,p.agent_id)
    LEFT JOIN agent_draft_revision r ON (r.scope_id,r.agent_id,r.revision)=(p.scope_id,p.agent_id,p.source_revision)
    LEFT JOIN received_items() x ON (x.resource_id,x.version)=(b.resource_id,b.version)
    WHERE b.available AND p.disabled_at IS NULL
      AND b.scope_id=nullif(current_setting('app.scope_id',true),'')::bigint;

CREATE TABLE input_draft (
    scope_id bigint, draft_id bigint GENERATED ALWAYS AS IDENTITY,
    resource_id bigint NOT NULL, version integer NOT NULL,
    root_id bigint, revision_no integer,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope_id,draft_id),
    UNIQUE (scope_id,root_id,revision_no),
    CHECK ((root_id IS NULL) = (revision_no IS NULL)),
    FOREIGN KEY (scope_id,resource_id,version) REFERENCES resource_version,
    FOREIGN KEY (scope_id,root_id,revision_no) REFERENCES revision ON DELETE CASCADE
);
CREATE TRIGGER fixed BEFORE UPDATE ON input_draft
    FOR EACH ROW EXECUTE FUNCTION fixed_fields('root_id','revision_no');
CREATE TABLE input_file (
    scope_id bigint, draft_id bigint, file_id bigint GENERATED ALWAYS AS IDENTITY,
    version integer NOT NULL DEFAULT 1 CHECK (version=1),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 160),
    mime text NOT NULL CHECK (mime IN ('text/plain','text/markdown','image/png','image/jpeg')),
    object_key text NOT NULL UNIQUE CHECK(object_key ~ '^inputs/v1/[0-9a-f]{32}$'),
    digest digest256 NOT NULL, size_bytes integer NOT NULL CHECK (size_bytes BETWEEN 0 AND 4194304),
    ordinal integer CHECK (ordinal BETWEEN 1 AND 8),
    PRIMARY KEY (scope_id,file_id,version),
    FOREIGN KEY (scope_id,draft_id) REFERENCES input_draft ON DELETE CASCADE,
    UNIQUE (scope_id,draft_id,ordinal)
);
CREATE TRIGGER fixed BEFORE UPDATE ON input_file
    FOR EACH ROW EXECUTE FUNCTION fixed_fields('ordinal');
CREATE TABLE input_disposal (
    scope_id bigint NOT NULL, object_key text PRIMARY KEY,
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE FUNCTION enqueue_disposal() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    INSERT INTO public.input_disposal(scope_id,object_key) VALUES(OLD.scope_id,OLD.object_key);
    RETURN OLD;
END $$;
CREATE TRIGGER dispose AFTER DELETE ON input_file FOR EACH ROW EXECUTE FUNCTION enqueue_disposal();
ALTER TABLE input_draft ENABLE ROW LEVEL SECURITY;
ALTER TABLE input_file ENABLE ROW LEVEL SECURITY;
ALTER TABLE input_disposal ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON input_draft USING(scope_id IN (SELECT scope_id FROM membership WHERE enabled)
    AND (root_id IS NULL OR root_id IN (SELECT root_id FROM root_task WHERE scope_id=input_draft.scope_id)))
    WITH CHECK (scope_id IN (SELECT scope_id FROM membership WHERE enabled));
CREATE POLICY own ON input_file USING(EXISTS(SELECT FROM input_draft d
    WHERE (d.scope_id,d.draft_id)=(input_file.scope_id,input_file.draft_id)));
CREATE POLICY own ON input_disposal USING(scope_id IN (SELECT scope_id FROM membership WHERE enabled));

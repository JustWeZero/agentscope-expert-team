CREATE TABLE agent_draft (
    scope_id bigint REFERENCES membership ON DELETE CASCADE,
    agent_id bigint GENERATED ALWAYS AS IDENTITY,
    kind text NOT NULL CHECK (kind IN ('supervisor','native','external')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    is_default boolean NOT NULL DEFAULT false CHECK (NOT is_default OR kind = 'supervisor'),
    create_key digest256 NOT NULL,
    create_hash digest256 NOT NULL,
    PRIMARY KEY (scope_id,agent_id),
    UNIQUE (scope_id,create_key)
);
CREATE UNIQUE INDEX agent_default_supervisor ON agent_draft(scope_id) WHERE is_default;

CREATE TABLE agent_draft_revision (
    scope_id bigint,
    agent_id bigint,
    revision integer CHECK (revision > 0),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 80 AND name = btrim(name)),
    content jsonb NOT NULL CHECK (jsonb_typeof(content) = 'object' AND content->>'name' IS NOT DISTINCT FROM name),
    PRIMARY KEY (scope_id,agent_id,revision),
    FOREIGN KEY (scope_id,agent_id) REFERENCES agent_draft ON DELETE CASCADE
);
ALTER TABLE agent_draft ADD CONSTRAINT agent_current_revision
    FOREIGN KEY (scope_id,agent_id,revision) REFERENCES agent_draft_revision
    DEFERRABLE INITIALLY DEFERRED;

CREATE TRIGGER fixed BEFORE UPDATE ON agent_draft FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('revision','is_default');
CREATE TRIGGER fixed BEFORE UPDATE ON agent_draft_revision FOR EACH ROW
    EXECUTE FUNCTION fixed_fields();

CREATE FUNCTION guard_agent_draft_revision() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.revision = 1 THEN RETURN NEW; END IF;
    ELSIF NEW.revision = OLD.revision + 1 THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'invalid agent draft revision' USING ERRCODE = '23514';
END $$;
REVOKE ALL ON FUNCTION guard_agent_draft_revision() FROM PUBLIC;
CREATE TRIGGER guard_revision BEFORE INSERT OR UPDATE ON agent_draft FOR EACH ROW
    EXECUTE FUNCTION guard_agent_draft_revision();

ALTER TABLE agent_draft ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_draft_revision ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_visible_scope ON agent_draft USING (
    scope_id = nullif(current_setting('app.scope_id',true),'')::bigint AND EXISTS (
        SELECT FROM identity_membership m JOIN workspace w USING(org_id,workspace_id)
        WHERE m.scope_id=agent_draft.scope_id AND m.enabled AND w.archived_at IS NULL
    )
);
CREATE POLICY own_visible_scope ON agent_draft_revision USING (
    EXISTS (SELECT FROM agent_draft d
            WHERE (d.scope_id,d.agent_id)=(agent_draft_revision.scope_id,agent_draft_revision.agent_id))
);

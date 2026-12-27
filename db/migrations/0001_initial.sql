-- PostgreSQL 15+. One database per installation. No seed data.
CREATE DOMAIN digest256 AS bytea CHECK (octet_length(VALUE) = 32);
CREATE DOMAIN nonempty AS text CHECK (btrim(VALUE) <> '');

CREATE TABLE organization (
    org_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY
);
CREATE UNIQUE INDEX single_organization ON organization ((true));

CREATE TABLE principal (
    org_id bigint REFERENCES organization,
    principal_id bigint GENERATED ALWAYS AS IDENTITY,
    is_owner boolean NOT NULL DEFAULT false,
    PRIMARY KEY (org_id, principal_id)
);
CREATE UNIQUE INDEX one_owner ON principal (org_id) WHERE is_owner;

CREATE TABLE workspace (
    org_id bigint REFERENCES organization,
    workspace_id bigint GENERATED ALWAYS AS IDENTITY,
    kind text NOT NULL CHECK (kind IN ('public', 'personal', 'shared')),
    personal_owner bigint,
    PRIMARY KEY (org_id, workspace_id),
    FOREIGN KEY (org_id, personal_owner) REFERENCES principal,
    CHECK ((kind = 'personal') = (personal_owner IS NOT NULL)),
    UNIQUE (org_id, personal_owner)
);
CREATE UNIQUE INDEX one_public_space ON workspace (org_id) WHERE kind = 'public';

CREATE TABLE membership (
    scope_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    org_id bigint NOT NULL,
    workspace_id bigint NOT NULL,
    principal_id bigint NOT NULL,
    enabled boolean NOT NULL DEFAULT true,
    UNIQUE (org_id, workspace_id, principal_id),
    FOREIGN KEY (org_id, workspace_id) REFERENCES workspace,
    FOREIGN KEY (org_id, principal_id) REFERENCES principal
);

-- A service may change only the explicitly listed columns of an existing row.
CREATE FUNCTION fixed_fields() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_NARGS = 0 OR (to_jsonb(NEW) - TG_ARGV) IS DISTINCT FROM (to_jsonb(OLD) - TG_ARGV) THEN
        RAISE EXCEPTION 'immutable fields in %', TG_TABLE_NAME USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON membership FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('enabled');

CREATE FUNCTION check_personal_space() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM workspace WHERE org_id = NEW.org_id
        AND workspace_id = NEW.workspace_id AND personal_owner <> NEW.principal_id) THEN
        RAISE EXCEPTION 'private workspace' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER private_space BEFORE INSERT ON membership FOR EACH ROW
    EXECUTE FUNCTION check_personal_space();
CREATE TRIGGER fixed BEFORE UPDATE ON workspace FOR EACH ROW EXECUTE FUNCTION fixed_fields();

CREATE TABLE resource (
    scope_id bigint REFERENCES membership,
    resource_id bigint GENERATED ALWAYS AS IDENTITY,
    kind nonempty NOT NULL,
    name nonempty NOT NULL,
    PRIMARY KEY (scope_id, resource_id),
    UNIQUE (scope_id, kind, name)
);
CREATE TABLE resource_version (
    scope_id bigint,
    resource_id bigint,
    version integer CHECK (version > 0),
    content_hash digest256 NOT NULL,
    binding_ref uuid NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (scope_id, resource_id, version),
    FOREIGN KEY (scope_id, resource_id) REFERENCES resource
);

CREATE TABLE conversation (
    scope_id bigint REFERENCES membership,
    conversation_id bigint GENERATED ALWAYS AS IDENTITY,
    PRIMARY KEY (scope_id, conversation_id)
);
CREATE TABLE root_task (
    scope_id bigint,
    root_id bigint GENERATED ALWAYS AS IDENTITY,
    conversation_id bigint NOT NULL,
    revision_no integer NOT NULL DEFAULT 1,
    stop_epoch bigint NOT NULL DEFAULT 0 CHECK (stop_epoch >= 0),
    state text NOT NULL DEFAULT 'active'
        CHECK (state IN ('active','waiting','done','partial','failed','cancelled')),
    PRIMARY KEY (scope_id, root_id),
    FOREIGN KEY (scope_id, conversation_id) REFERENCES conversation ON DELETE CASCADE
);
CREATE INDEX conversation_roots ON root_task (scope_id, conversation_id, root_id);
CREATE TABLE revision (
    scope_id bigint,
    root_id bigint,
    revision_no integer CHECK (revision_no > 0),
    input_hash digest256 NOT NULL,
    PRIMARY KEY (scope_id, root_id, revision_no),
    FOREIGN KEY (scope_id, root_id) REFERENCES root_task ON DELETE CASCADE
);
ALTER TABLE root_task ADD CONSTRAINT current_revision
    FOREIGN KEY (scope_id, root_id, revision_no) REFERENCES revision
    DEFERRABLE INITIALLY DEFERRED;

CREATE FUNCTION guard_root() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state NOT IN ('active','waiting')
        OR NEW.revision_no NOT BETWEEN OLD.revision_no AND OLD.revision_no + 1
        OR NEW.stop_epoch < OLD.stop_epoch
        OR (NEW.state = 'cancelled' AND NEW.stop_epoch = OLD.stop_epoch) THEN
        RAISE EXCEPTION 'invalid root transition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON root_task FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('state','revision_no','stop_epoch');
CREATE TRIGGER guard BEFORE UPDATE ON root_task FOR EACH ROW EXECUTE FUNCTION guard_root();

CREATE TABLE receipt (
    scope_id bigint REFERENCES membership,
    command nonempty,
    key_hash digest256,
    input_hash digest256,
    root_id bigint,
    receipt_id uuid DEFAULT gen_random_uuid() UNIQUE,
    PRIMARY KEY (scope_id, command, key_hash),
    FOREIGN KEY (scope_id, root_id) REFERENCES root_task ON DELETE SET NULL (root_id),
    CHECK ((root_id IS NULL AND input_hash IS NULL AND receipt_id IS NULL) OR
           (root_id IS NOT NULL AND input_hash IS NOT NULL AND receipt_id IS NOT NULL))
);
CREATE INDEX receipts_by_root ON receipt (scope_id, root_id) WHERE root_id IS NOT NULL;
CREATE FUNCTION seal_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.root_id IS NOT NULL OR OLD.root_id IS NULL THEN
        RAISE EXCEPTION 'receipt cannot be rebound' USING ERRCODE = '23514';
    END IF;
    NEW.input_hash := NULL;
    NEW.receipt_id := NULL;
    RETURN NEW;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON receipt FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('root_id','input_hash','receipt_id');
CREATE TRIGGER seal BEFORE UPDATE ON receipt FOR EACH ROW EXECUTE FUNCTION seal_receipt();

CREATE TABLE task (
    scope_id bigint,
    task_id bigint GENERATED ALWAYS AS IDENTITY,
    root_id bigint NOT NULL,
    revision_no integer NOT NULL,
    stop_epoch bigint NOT NULL DEFAULT 0,
    resource_id bigint NOT NULL,
    version integer NOT NULL,
    attempt_no integer NOT NULL DEFAULT 1,
    state text NOT NULL DEFAULT 'ready'
        CHECK (state IN ('ready','running','waiting','done','failed','cancelled')),
    ready_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    holder nonempty,
    claimed_at timestamptz,
    lease_duration interval NOT NULL DEFAULT interval '30 seconds'
        CHECK (lease_duration > interval '0 seconds'
               AND extract(year FROM lease_duration) = 0 AND extract(month FROM lease_duration) = 0),
    due timestamptz,
    PRIMARY KEY (scope_id, task_id),
    FOREIGN KEY (scope_id, root_id, revision_no) REFERENCES revision ON DELETE CASCADE,
    FOREIGN KEY (scope_id, resource_id, version) REFERENCES resource_version,
    CHECK (CASE WHEN state = 'running' THEN
        lease_epoch > 0 AND holder IS NOT NULL AND claimed_at IS NOT NULL
        AND due IS NOT NULL AND due > claimed_at
        ELSE holder IS NULL AND claimed_at IS NULL AND due IS NULL END)
);
CREATE INDEX tasks_by_root ON task (scope_id, root_id, revision_no);
CREATE INDEX ready_tasks ON task (ready_at, task_id) WHERE state = 'ready';
CREATE INDEX expired_tasks ON task (due, task_id) WHERE state = 'running';
CREATE TABLE attempt (
    scope_id bigint,
    task_id bigint,
    attempt_no integer CHECK (attempt_no > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope_id, task_id, attempt_no),
    FOREIGN KEY (scope_id, task_id) REFERENCES task ON DELETE CASCADE
);
ALTER TABLE task ADD CONSTRAINT current_attempt
    FOREIGN KEY (scope_id, task_id, attempt_no) REFERENCES attempt
    DEFERRABLE INITIALLY DEFERRED;

CREATE FUNCTION guard_task() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    t timestamptz;
BEGIN
    IF NEW.state IN ('ready','running','done') THEN
        PERFORM FROM root_task WHERE scope_id = NEW.scope_id AND root_id = NEW.root_id
            AND revision_no = NEW.revision_no AND stop_epoch = NEW.stop_epoch
            AND state = 'active' FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'inactive revision' USING ERRCODE = '23514';
        END IF;
        PERFORM FROM membership WHERE scope_id = NEW.scope_id AND enabled FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'inactive scope' USING ERRCODE = '23514';
        END IF;
        PERFORM FROM resource_version v JOIN resource USING (scope_id, resource_id)
            WHERE scope_id = NEW.scope_id AND resource_id = NEW.resource_id AND kind = 'agent'
            AND version = NEW.version AND revoked_at IS NULL FOR SHARE OF v;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'invalid version' USING ERRCODE = '23514';
        END IF;
    END IF;
    IF (TG_OP = 'INSERT' OR NEW.attempt_no <> OLD.attempt_no)
       AND (NEW.state <> 'ready' OR NEW.attempt_no <> coalesce(OLD.attempt_no,0) + 1) THEN
        RAISE EXCEPTION 'invalid attempt' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.state IN ('done','cancelled') OR
           (OLD.state <> 'failed' AND NEW.attempt_no <> OLD.attempt_no) OR
           (OLD.state = 'failed' AND NEW.attempt_no = OLD.attempt_no) THEN
            RAISE EXCEPTION 'closed task' USING ERRCODE = '23514';
        END IF;
        IF NEW.state = 'done' AND (OLD.state <> 'running' OR OLD.due <= clock_timestamp()) THEN
            RAISE EXCEPTION 'inactive completion' USING ERRCODE = '23514';
        ELSIF NEW.state = 'running' THEN
            t := clock_timestamp();
            IF NEW.lease_epoch = OLD.lease_epoch + 1 AND
               ((OLD.state = 'ready' AND OLD.ready_at <= t) OR
                (OLD.state = 'running' AND OLD.due <= t)) THEN
                NEW.claimed_at := t;
            ELSIF OLD.state <> 'running' OR OLD.due <= t OR NEW.lease_epoch <> OLD.lease_epoch
                OR NEW.holder IS DISTINCT FROM OLD.holder OR NEW.claimed_at IS DISTINCT FROM OLD.claimed_at
                OR NEW.lease_duration IS DISTINCT FROM OLD.lease_duration THEN
                RAISE EXCEPTION 'invalid lease' USING ERRCODE = '23514';
            END IF;
            NEW.due := t + NEW.lease_duration;
        ELSIF NEW.lease_epoch <> OLD.lease_epoch THEN
            RAISE EXCEPTION 'invalid epoch change' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON task FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('state','attempt_no','ready_at','lease_epoch','holder',
                                  'claimed_at','lease_duration','due');
CREATE TRIGGER guard BEFORE INSERT OR UPDATE ON task FOR EACH ROW EXECUTE FUNCTION guard_task();

CREATE TABLE event (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    event_id bigint GENERATED ALWAYS AS IDENTITY,
    kind nonempty NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope_id, task_id, attempt_no, event_id),
    FOREIGN KEY (scope_id, task_id, attempt_no) REFERENCES attempt ON DELETE CASCADE
);
CREATE INDEX event_cursor ON event (scope_id, event_id);
CREATE TABLE outbox (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    action nonempty,
    action_version nonempty,
    event_id bigint NOT NULL,
    consumed_at timestamptz,
    PRIMARY KEY (scope_id, task_id, attempt_no, action, action_version),
    FOREIGN KEY (scope_id, task_id, attempt_no, event_id) REFERENCES event ON DELETE CASCADE
);
CREATE INDEX pending_actions ON outbox (event_id) WHERE consumed_at IS NULL;
CREATE TRIGGER fixed BEFORE UPDATE ON outbox FOR EACH ROW EXECUTE FUNCTION fixed_fields('consumed_at');
CREATE TRIGGER consumed BEFORE UPDATE ON outbox FOR EACH ROW
    WHEN (OLD.consumed_at IS NOT NULL) EXECUTE FUNCTION fixed_fields();

CREATE TABLE step (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    call_path nonempty,
    step_no integer CHECK (step_no > 0),
    input_hash digest256 NOT NULL,
    PRIMARY KEY (scope_id, task_id, attempt_no, call_path, step_no),
    FOREIGN KEY (scope_id, task_id, attempt_no) REFERENCES attempt ON DELETE CASCADE
);
CREATE TABLE stored_object (
    scope_id bigint,
    task_id bigint,
    object_key nonempty UNIQUE CHECK (object_key LIKE 'data/_%'),
    bytes bigint NOT NULL CHECK (bytes >= 0),
    sha256 digest256 NOT NULL,
    PRIMARY KEY (scope_id, task_id, object_key),
    FOREIGN KEY (scope_id, task_id) REFERENCES task ON DELETE CASCADE
);
CREATE TABLE checkpoint (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    call_path nonempty,
    step_no integer,
    lease_epoch bigint NOT NULL CHECK (lease_epoch > 0),
    manifest_key nonempty NOT NULL UNIQUE CHECK (manifest_key LIKE 'manifest/_%'),
    bytes bigint NOT NULL CHECK (bytes > 0),
    sha256 digest256 NOT NULL,
    format_version integer NOT NULL CHECK (format_version > 0),
    framework_version nonempty NOT NULL,
    event_id bigint NOT NULL,
    PRIMARY KEY (scope_id, task_id, attempt_no, call_path, step_no),
    FOREIGN KEY (scope_id, task_id, attempt_no, call_path, step_no) REFERENCES step ON DELETE CASCADE,
    FOREIGN KEY (scope_id, task_id, attempt_no, event_id) REFERENCES event DEFERRABLE INITIALLY DEFERRED,
    UNIQUE (scope_id, task_id, attempt_no, event_id)
);
CREATE VIEW current_checkpoint WITH (security_invoker = true) AS
    SELECT DISTINCT ON (scope_id, task_id, attempt_no, call_path) *
    FROM checkpoint ORDER BY scope_id, task_id, attempt_no, call_path, step_no DESC;

-- Insert the edges before publishing the header. After publication the set is closed.
CREATE TABLE object_ref (
    scope_id bigint,
    task_id bigint,
    attempt_no integer,
    call_path nonempty,
    step_no integer,
    logical_name nonempty,
    object_key nonempty NOT NULL,
    PRIMARY KEY (scope_id, task_id, attempt_no, call_path, step_no, logical_name),
    FOREIGN KEY (scope_id, task_id, attempt_no, call_path, step_no)
        REFERENCES checkpoint ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (scope_id, task_id, object_key) REFERENCES stored_object DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX reverse_refs ON object_ref (object_key);

-- Acquire the task first. Read the wall clock only after all conflicting writes finish.
CREATE FUNCTION lock_execution(s bigint, id bigint) RETURNS task LANGUAGE plpgsql AS $$
DECLARE
    current_task task;
BEGIN
    SELECT * INTO current_task FROM task WHERE scope_id = s AND task_id = id FOR UPDATE;
    IF NOT FOUND OR current_task.state <> 'running' THEN
        RETURN NULL;
    END IF;
    PERFORM FROM root_task r, resource_version v, membership m
        WHERE r.scope_id = s AND r.root_id = current_task.root_id AND r.state = 'active'
        AND r.revision_no = current_task.revision_no AND r.stop_epoch = current_task.stop_epoch
        AND v.scope_id = s AND v.resource_id = current_task.resource_id
        AND v.version = current_task.version AND v.revoked_at IS NULL
        AND m.scope_id = s AND m.enabled FOR SHARE;
    IF NOT FOUND OR current_task.due <= clock_timestamp() THEN
        RETURN NULL;
    END IF;
    RETURN current_task;
END $$;

CREATE FUNCTION guard_checkpoint() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    current_task task;
BEGIN
    current_task := lock_execution(NEW.scope_id, NEW.task_id);
    IF current_task.attempt_no IS DISTINCT FROM NEW.attempt_no THEN
        RAISE EXCEPTION 'inactive attempt' USING ERRCODE = '23514';
    END IF;
    IF TG_TABLE_NAME = 'object_ref' THEN
        IF EXISTS (SELECT FROM checkpoint WHERE scope_id = NEW.scope_id AND task_id = NEW.task_id
            AND attempt_no = NEW.attempt_no AND call_path = NEW.call_path AND step_no = NEW.step_no) THEN
            RAISE EXCEPTION 'sealed manifest' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF NEW.step_no > 1 AND NOT EXISTS (SELECT FROM checkpoint WHERE scope_id = NEW.scope_id
            AND task_id = NEW.task_id AND attempt_no = NEW.attempt_no
            AND call_path = NEW.call_path AND step_no = NEW.step_no - 1) THEN
            RAISE EXCEPTION 'missing predecessor' USING ERRCODE = '23514';
        END IF;
        IF TG_TABLE_NAME = 'step' THEN
            RETURN NEW;
        END IF;
        IF NOT EXISTS (SELECT FROM object_ref WHERE scope_id = NEW.scope_id AND task_id = NEW.task_id
            AND attempt_no = NEW.attempt_no AND call_path = NEW.call_path AND step_no = NEW.step_no) THEN
            RAISE EXCEPTION 'empty manifest' USING ERRCODE = '23514';
        END IF;
        IF current_task.lease_epoch <> NEW.lease_epoch THEN
            RAISE EXCEPTION 'stale checkpoint' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard BEFORE INSERT ON step FOR EACH ROW EXECUTE FUNCTION guard_checkpoint();
CREATE TRIGGER guard BEFORE INSERT ON object_ref FOR EACH ROW EXECUTE FUNCTION guard_checkpoint();
CREATE TRIGGER guard BEFORE INSERT ON checkpoint FOR EACH ROW EXECUTE FUNCTION guard_checkpoint();

-- Only the accepting service issues an intent. Neither attempt nor request ID is its identity.
CREATE TABLE intent (
    scope_id bigint,
    task_id bigint NOT NULL,
    business_key uuid,
    operation_id bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    revoked_at timestamptz,
    PRIMARY KEY (scope_id, business_key),
    UNIQUE (scope_id, task_id, business_key, operation_id),
    FOREIGN KEY (scope_id, task_id) REFERENCES task ON DELETE CASCADE
);
CREATE FUNCTION revoke_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL THEN
        RAISE EXCEPTION 'irrevocable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON intent FOR EACH ROW EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER revoke BEFORE UPDATE ON intent FOR EACH ROW EXECUTE FUNCTION revoke_once();
CREATE TRIGGER fixed BEFORE UPDATE ON resource_version FOR EACH ROW EXECUTE FUNCTION fixed_fields('revoked_at');
CREATE TRIGGER revoke BEFORE UPDATE ON resource_version FOR EACH ROW EXECUTE FUNCTION revoke_once();

CREATE TABLE operation (
    scope_id bigint NOT NULL,
    task_id bigint NOT NULL,
    business_key uuid NOT NULL,
    operation_id bigint PRIMARY KEY,
    attempt_no integer NOT NULL,
    call_path nonempty NOT NULL,
    step_no integer NOT NULL,
    connection_id bigint NOT NULL,
    connection_version integer NOT NULL,
    remote_identity_version uuid NOT NULL,
    credential_version uuid NOT NULL,
    queryable boolean NOT NULL,
    query_ref uuid,
    observation text NOT NULL DEFAULT 'prepared'
        CHECK (observation IN ('prepared','sending','accepted','unknown','succeeded','failed','remote_cancelled')),
    marked_at timestamptz,
    observed_at timestamptz,
    receipt_ref uuid,
    tracking text NOT NULL DEFAULT 'active' CHECK (tracking IN ('active','stopped')),
    UNIQUE (scope_id, business_key),
    FOREIGN KEY (scope_id, task_id, business_key, operation_id)
        REFERENCES intent (scope_id, task_id, business_key, operation_id) ON DELETE CASCADE,
    FOREIGN KEY (scope_id, task_id, attempt_no, call_path, step_no) REFERENCES step DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (scope_id, connection_id, connection_version) REFERENCES resource_version,
    CHECK ((observation IN ('succeeded','failed','remote_cancelled')) = (receipt_ref IS NOT NULL)),
    CHECK ((observation = 'prepared') = (marked_at IS NULL))
);
CREATE INDEX operations_by_task ON operation (scope_id, task_id);

CREATE FUNCTION guard_operation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    current_task task;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.observation <> 'prepared' OR NEW.tracking <> 'active' OR NEW.observed_at IS NOT NULL THEN
            RAISE EXCEPTION 'must prepare first' USING ERRCODE = '23514';
        END IF;
    ELSE
        IF OLD.tracking = 'stopped' AND NEW.tracking <> OLD.tracking THEN
            RAISE EXCEPTION 'tracking closed' USING ERRCODE = '23514';
        END IF;
        IF NEW.observation = OLD.observation THEN
            IF NEW.receipt_ref IS DISTINCT FROM OLD.receipt_ref THEN
                RAISE EXCEPTION 'receipt immutable' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END IF;
        IF OLD.receipt_ref IS NOT NULL OR NEW.observation = 'prepared'
            OR (OLD.observation = 'prepared') <> (NEW.observation = 'sending')
            OR (NEW.observation = 'sending' AND NEW.tracking <> 'active')
            OR (OLD.observation = 'accepted' AND NEW.observation = 'unknown') THEN
            RAISE EXCEPTION 'invalid observation transition' USING ERRCODE = '23514';
        END IF;
        IF NEW.observation = 'sending' THEN
            NEW.marked_at := clock_timestamp();
        ELSE
            NEW.observed_at := clock_timestamp();
        END IF;
    END IF;
    IF NEW.observation IN ('prepared','sending') THEN
        PERFORM FROM intent WHERE scope_id = NEW.scope_id AND task_id = NEW.task_id
            AND business_key = NEW.business_key AND operation_id = NEW.operation_id
            AND revoked_at IS NULL FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'no live intent' USING ERRCODE = '23503';
        END IF;
        PERFORM FROM resource_version v JOIN resource USING (scope_id, resource_id)
            WHERE scope_id = NEW.scope_id AND resource_id = NEW.connection_id AND kind = 'connection'
            AND version = NEW.connection_version AND revoked_at IS NULL FOR SHARE OF v;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'inactive connection' USING ERRCODE = '23514';
        END IF;
        current_task := lock_execution(NEW.scope_id, NEW.task_id);
        IF current_task.task_id IS NULL OR
           (TG_OP = 'INSERT' AND current_task.attempt_no <> NEW.attempt_no) THEN
            RAISE EXCEPTION 'inactive operation' USING ERRCODE = '23514';
        END IF;
        IF EXISTS (SELECT FROM checkpoint WHERE scope_id = NEW.scope_id AND task_id = NEW.task_id
            AND attempt_no = NEW.attempt_no AND call_path = NEW.call_path AND step_no = NEW.step_no) THEN
            RAISE EXCEPTION 'step already committed' USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fixed BEFORE UPDATE ON operation FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('observation','receipt_ref','tracking');
CREATE TRIGGER guard BEFORE INSERT OR UPDATE ON operation FOR EACH ROW EXECUTE FUNCTION guard_operation();

CREATE TABLE verification (
    operation_id bigint PRIMARY KEY,
    scope_id bigint NOT NULL,
    connection_id bigint NOT NULL,
    connection_version integer NOT NULL,
    remote_identity_version uuid NOT NULL,
    credential_version uuid NOT NULL,
    queryable boolean NOT NULL,
    query_ref uuid,
    observation text NOT NULL CHECK (observation IN ('sending','accepted','unknown')),
    marked_at timestamptz NOT NULL,
    observed_at timestamptz,
    FOREIGN KEY (scope_id, connection_id, connection_version) REFERENCES resource_version
);
CREATE FUNCTION retain_unresolved() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
    SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT FROM public.intent WHERE operation_id = OLD.operation_id) THEN
        RAISE EXCEPTION 'cannot detach operation from intent' USING ERRCODE = '23514';
    END IF;
    IF OLD.observation NOT IN ('sending','accepted','unknown') THEN
        RETURN OLD;
    END IF;
    INSERT INTO public.verification VALUES
        (OLD.operation_id, OLD.scope_id, OLD.connection_id, OLD.connection_version,
         OLD.remote_identity_version, OLD.credential_version, OLD.queryable, OLD.query_ref,
         OLD.observation, OLD.marked_at, OLD.observed_at);
    RETURN OLD;
END $$;
REVOKE ALL ON FUNCTION retain_unresolved() FROM PUBLIC;
CREATE TRIGGER retain BEFORE DELETE ON operation FOR EACH ROW
    EXECUTE FUNCTION retain_unresolved();

-- The authenticated service sets the scope locally for each transaction.
ALTER TABLE membership ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_membership ON membership USING
    (scope_id = nullif(current_setting('app.scope_id', true),'')::bigint AND enabled);
DO $$
DECLARE
    rel text;
BEGIN
    FOREACH rel IN ARRAY ARRAY['resource','conversation','revision','attempt','step',
            'stored_object','checkpoint','object_ref','event','verification'] LOOP
        EXECUTE format('CREATE TRIGGER fixed BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION fixed_fields()', rel);
    END LOOP;
    FOREACH rel IN ARRAY ARRAY['resource','resource_version','conversation','root_task','revision',
            'receipt','task','attempt','step','stored_object','checkpoint','object_ref','event',
            'outbox','intent','operation'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', rel);
        EXECUTE format('CREATE POLICY own_scope ON %I USING
            (scope_id IN (SELECT scope_id FROM membership WHERE enabled))', rel);
    END LOOP;
END $$;
CREATE POLICY visible_receipt ON receipt AS RESTRICTIVE FOR SELECT USING (root_id IS NOT NULL);

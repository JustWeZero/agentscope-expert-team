-- A lease may publish many different steps. The checkpoint PK and event FK
-- identify those steps. Keep the previous uniqueness rule for all other events.
DROP INDEX lease_events;
CREATE UNIQUE INDEX lease_events ON event (scope_id, task_id, attempt_no, kind, lease_epoch)
    WHERE lease_epoch IS NOT NULL AND kind <> 'step.completed';
CREATE UNIQUE INDEX step_actions ON outbox (scope_id,task_id,attempt_no,event_id)
    WHERE action='step.next';

CREATE FUNCTION close_step_actions() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE outbox SET consumed_at=clock_timestamp()
    WHERE scope_id=OLD.scope_id AND task_id=OLD.task_id AND attempt_no=OLD.attempt_no
      AND action='step.next' AND consumed_at IS NULL;
    RETURN NEW;
END $$;
CREATE TRIGGER close_steps AFTER UPDATE OF state ON task FOR EACH ROW
    WHEN (NEW.state IN ('cancelled','failed','done')) EXECUTE FUNCTION close_step_actions();

-- Deliberately not cascaded with task. The collector must see work after deletion.
CREATE TABLE checkpoint_upload (
    object_key text PRIMARY KEY CHECK (object_key ~ '^(data|manifest)/v1/[0-9]+/[0-9]+/[0-9]+/[0-9]+/[0-9]+/[0-9]+/[0-9]+/[a-zA-Z0-9_-]{1,64}/[0-9]+/[0-9a-f]{32}/[0-9a-f]{64}$'),
    scope_id bigint NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '1 hour',
    deleting_at timestamptz
);
CREATE INDEX upload_expiry ON checkpoint_upload (expires_at);
ALTER TABLE checkpoint_upload ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_scope ON checkpoint_upload USING
    (scope_id IN (SELECT scope_id FROM membership WHERE enabled));

-- Lock the reservation exactly where a fresh key becomes visible. A late
-- uploader cannot publish an expired, marked or already reclaimed key.
CREATE FUNCTION guard_upload() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    k text;
    deadline timestamptz;
BEGIN
    IF TG_TABLE_NAME='stored_object' THEN
        k := NEW.object_key;
    ELSE
        k := NEW.manifest_key;
    END IF;
    IF split_part(k,'/',2)='v1' THEN
        SELECT expires_at INTO deadline FROM checkpoint_upload
          WHERE object_key=k AND scope_id=NEW.scope_id AND deleting_at IS NULL FOR UPDATE;
        IF NOT FOUND OR deadline <= clock_timestamp() THEN
            RAISE EXCEPTION 'upload expired' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_upload BEFORE INSERT ON stored_object FOR EACH ROW EXECUTE FUNCTION guard_upload();
CREATE TRIGGER check_upload BEFORE INSERT ON checkpoint FOR EACH ROW EXECUTE FUNCTION guard_upload();

-- Take a fresh snapshot after locking. Published data are retained through
-- their last task reference. The definer can see references of revoked users.
CREATE FUNCTION collect_uploads(inventory text[]) RETURNS SETOF text
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    k text;
BEGIN
    -- A delayed PUT can arrive after an expired reservation was swept.
    -- Rediscover only this installation's dedicated v1 prefixes.
    -- Rediscovery must never renew publication rights for a stale upload.
    INSERT INTO public.checkpoint_upload(object_key,scope_id,deleting_at)
        SELECT key,split_part(key,'/',7)::bigint,clock_timestamp() FROM unnest(inventory) key
        ON CONFLICT DO NOTHING;
    FOR k IN SELECT u.object_key FROM public.checkpoint_upload u
        WHERE u.expires_at<=statement_timestamp()
        AND NOT EXISTS (SELECT FROM public.stored_object o WHERE o.object_key=u.object_key)
        AND NOT EXISTS (SELECT FROM public.checkpoint c WHERE c.manifest_key=u.object_key)
        ORDER BY u.expires_at LIMIT 500 FOR UPDATE SKIP LOCKED
    LOOP
        IF NOT EXISTS (SELECT FROM public.stored_object o WHERE o.object_key=k)
           AND NOT EXISTS (SELECT FROM public.checkpoint c WHERE c.manifest_key=k) THEN
            UPDATE public.checkpoint_upload SET deleting_at=clock_timestamp() WHERE object_key=k;
            RETURN NEXT k;
        END IF;
    END LOOP;
END $$;
CREATE FUNCTION finish_collection(keys text[]) RETURNS void
    LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    DELETE FROM public.checkpoint_upload WHERE object_key=ANY(keys) AND deleting_at IS NOT NULL
$$;
REVOKE ALL ON FUNCTION collect_uploads(text[]),finish_collection(text[]) FROM PUBLIC;

-- Pre-0006 intents without a pin cannot authorize this service's first send.
ALTER TABLE intent
    ADD COLUMN request_hash digest256,
    ADD COLUMN connection_id bigint,
    ADD COLUMN connection_version integer,
    ADD COLUMN remote_identity_version uuid,
    ADD COLUMN credential_version uuid,
    ADD COLUMN query_ref uuid,
    ADD FOREIGN KEY (scope_id,connection_id,connection_version) REFERENCES resource_version,
    ADD CHECK (num_nonnulls(request_hash,connection_id,connection_version,
             remote_identity_version,credential_version) IN (0,5)
             AND (query_ref IS NULL OR request_hash IS NOT NULL));

CREATE FUNCTION check_operation_pin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM intent i WHERE i.operation_id=NEW.operation_id AND i.request_hash IS NOT NULL
       AND (i.connection_id,i.connection_version,i.remote_identity_version,i.credential_version,
            i.query_ref,i.query_ref IS NOT NULL) IS DISTINCT FROM
           (NEW.connection_id,NEW.connection_version,NEW.remote_identity_version,
            NEW.credential_version,NEW.query_ref,NEW.queryable)) THEN
        RAISE EXCEPTION 'operation binding mismatch' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_pin BEFORE INSERT ON operation FOR EACH ROW EXECUTE FUNCTION check_operation_pin();

CREATE FUNCTION clear_verification(s bigint,op bigint,c bigint,v integer,remote uuid,cred uuid,q uuid)
    RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
    WITH cleared AS (
        DELETE FROM public.verification
        WHERE scope_id=s AND operation_id=op AND connection_id=c AND connection_version=v
          AND remote_identity_version=remote AND credential_version=cred
          AND query_ref IS NOT DISTINCT FROM q AND queryable=(q IS NOT NULL)
        RETURNING 1
    ) SELECT EXISTS(SELECT FROM cleared)
$$;
REVOKE ALL ON FUNCTION clear_verification(bigint,bigint,bigint,integer,uuid,uuid,uuid) FROM PUBLIC;


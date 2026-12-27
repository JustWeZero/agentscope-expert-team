ALTER TABLE conversation
    ADD COLUMN title text CHECK (char_length(title) BETWEEN 1 AND 80 AND title ~ '[^[:space:]]');

DROP TRIGGER fixed ON conversation;
CREATE TRIGGER fixed BEFORE UPDATE ON conversation FOR EACH ROW EXECUTE FUNCTION fixed_fields('title');

-- Keep direct DELETE privileges away from the HTTP role. Lock the conversation
-- before its tasks, then rely on the existing FK cascades and receipt seals.
CREATE FUNCTION erase_conversation(expected_scope bigint,cid bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
DECLARE
    sid bigint := nullif(current_setting('app.scope_id',true),'')::bigint;
BEGIN
    IF sid IS DISTINCT FROM expected_scope THEN RETURN false; END IF;
    PERFORM 1 FROM public.membership WHERE scope_id=sid AND enabled FOR SHARE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM 1 FROM public.conversation
      WHERE scope_id=sid AND conversation_id=cid FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM t.task_id FROM public.task t JOIN public.root_task r USING(scope_id,root_id)
      WHERE r.scope_id=sid AND r.conversation_id=cid ORDER BY t.task_id FOR UPDATE OF t;
    DELETE FROM public.conversation WHERE scope_id=sid AND conversation_id=cid;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION erase_conversation(bigint,bigint) FROM PUBLIC;

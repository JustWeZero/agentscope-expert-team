-- A graph stop can retire one attempt while the rest of the team stays active.
CREATE FUNCTION finish_stopped_attempt() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path=pg_catalog,public,pg_temp AS $$
BEGIN
    IF NEW.state='cancelled' THEN
        UPDATE public.instance_input SET state='discarded'
         WHERE (scope_id,root_id,task_id,attempt_no)=(NEW.scope_id,NEW.root_id,NEW.task_id,NEW.attempt_no)
           AND state='queued';
    END IF;

    -- If the original supervisor alone stopped, no further supervisor turn
    -- will close this root. Serialize the last children before checking again.
    IF (SELECT state FROM public.task
         WHERE (scope_id,root_id,revision_no)=(NEW.scope_id,NEW.root_id,NEW.revision_no)
         ORDER BY task_id LIMIT 1) IS DISTINCT FROM 'cancelled' THEN
        RETURN NULL;
    END IF;
    PERFORM 1 FROM public.root_task
     WHERE (scope_id,root_id,revision_no,stop_epoch,state)=
           (NEW.scope_id,NEW.root_id,NEW.revision_no,NEW.stop_epoch,'active') FOR UPDATE;
    IF FOUND AND NOT EXISTS (
        SELECT FROM public.task WHERE (scope_id,root_id,revision_no,stop_epoch)=
            (NEW.scope_id,NEW.root_id,NEW.revision_no,NEW.stop_epoch)
            AND state IN ('ready','running','waiting')
    ) THEN
        UPDATE public.root_task SET state='cancelled',stop_epoch=stop_epoch+1
         WHERE (scope_id,root_id)=(NEW.scope_id,NEW.root_id);
    END IF;
    RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION finish_stopped_attempt() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER finish_stopped_attempt AFTER UPDATE OF state ON task
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (OLD.state<>NEW.state AND NEW.state IN ('done','failed','cancelled'))
    EXECUTE FUNCTION finish_stopped_attempt();

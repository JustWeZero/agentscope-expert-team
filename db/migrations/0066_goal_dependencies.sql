-- The security-definer material view cannot rely on the producer's output RLS.
-- Check its selected fields and task barriers too, without following goal_origin twice.
CREATE FUNCTION selection_valid(sid bigint,tid bigint) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    WITH RECURSIVE ancestors(id) AS (
        SELECT tid
        UNION
        SELECT b.source_id FROM public.task_barrier b JOIN ancestors a ON b.target_id=a.id
        WHERE b.scope_id=sid
    )
    SELECT NOT EXISTS (
        SELECT FROM ancestors a JOIN public.selected_input i ON (i.scope_id,i.target_id)=(sid,a.id)
        JOIN public.task t ON (t.scope_id,t.task_id)=(sid,i.source_id)
        LEFT JOIN public.preset_release p ON (p.scope_id,p.resource_id,p.version)=(sid,t.resource_id,t.version)
        WHERE t.attempt_no<>i.source_attempt OR t.state<>'done' OR p.available IS NOT TRUE
           OR EXISTS (SELECT FROM public.delegation_step n
                      WHERE (n.scope_id,n.replaces,n.replaced_attempt)=(sid,i.source_id,i.source_attempt))
    )
$$;
REVOKE ALL ON FUNCTION selection_valid(bigint,bigint) FROM PUBLIC;

CREATE OR REPLACE FUNCTION goal_valid(sid bigint,rid bigint) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE parent bigint;
BEGIN
    IF sid IS DISTINCT FROM nullif(current_setting('app.scope_id',true),'')::bigint THEN RETURN false; END IF;
    LOOP
        SELECT source_root_id INTO parent FROM public.goal_origin WHERE scope_id=sid AND root_id=rid;
        IF NOT FOUND THEN RETURN true; END IF;
        IF EXISTS (SELECT FROM public.goal_input i WHERE i.scope_id=sid AND i.root_id=rid AND (
            NOT EXISTS (SELECT FROM public.goal_material v WHERE (v.scope_id,v.root_id,v.input_no)=(sid,rid,i.input_no))
            OR (i.file_id IS NULL AND (
                NOT public.selection_valid(sid,i.task_id)
                OR EXISTS (SELECT FROM public.delegation_step n
                           WHERE (n.scope_id,n.replaces,n.replaced_attempt)=(sid,i.task_id,i.attempt_no))
            ))
        )) THEN RETURN false; END IF;
        rid := parent;
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION goal_task_valid(sid bigint,tid bigint) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT public.selection_valid(sid,tid) AND NOT EXISTS (
        SELECT FROM public.task t JOIN public.goal_origin g USING(scope_id,root_id)
        WHERE (t.scope_id,t.task_id)=(sid,tid) AND NOT public.goal_valid(sid,t.root_id)
    )
$$;

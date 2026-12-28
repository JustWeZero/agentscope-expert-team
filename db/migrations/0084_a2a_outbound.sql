CREATE TABLE a2a_exchange (
    operation_id bigint REFERENCES operation ON DELETE CASCADE,
    ordinal integer CHECK (ordinal > 0),
    message_id uuid NOT NULL UNIQUE,
    attempt_no integer NOT NULL,
    remote_task nonempty,
    remote_context nonempty,
    remote_question nonempty,
    question_id bigint,
    PRIMARY KEY(operation_id, ordinal),
    UNIQUE(operation_id,remote_question),
    CHECK (remote_task IS NULL OR remote_context IS NOT NULL),
    CHECK ((question_id IS NULL)=(remote_question IS NULL))
);
ALTER TABLE a2a_exchange ENABLE ROW LEVEL SECURITY;
CREATE POLICY linked ON a2a_exchange USING (EXISTS (
    SELECT FROM mcp_trace h WHERE h.operation_id=a2a_exchange.operation_id
));
CREATE TRIGGER fixed BEFORE UPDATE ON a2a_exchange FOR EACH ROW
    EXECUTE FUNCTION fixed_fields('remote_task','remote_context','remote_question','question_id');
CREATE FUNCTION check_a2a_exchange() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.question_id IS NOT NULL
        OR OLD.remote_task IS NOT NULL AND OLD.remote_task IS DISTINCT FROM NEW.remote_task
        OR OLD.remote_context IS NOT NULL AND OLD.remote_context IS DISTINCT FROM NEW.remote_context
        THEN RAISE check_violation; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER pin BEFORE UPDATE ON a2a_exchange FOR EACH ROW EXECUTE FUNCTION check_a2a_exchange();

CREATE TABLE a2a_verification (
    operation_id bigint PRIMARY KEY REFERENCES verification ON DELETE CASCADE,
    remote_task nonempty NOT NULL,
    remote_context nonempty NOT NULL
);
CREATE FUNCTION retain_a2a_handle() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
BEGIN
    IF EXISTS (SELECT FROM public.verification WHERE operation_id=OLD.operation_id) THEN
        INSERT INTO public.a2a_verification
            SELECT operation_id,remote_task,remote_context FROM public.a2a_exchange
            WHERE operation_id=OLD.operation_id AND remote_task IS NOT NULL ORDER BY ordinal DESC LIMIT 1;
    END IF;
    RETURN OLD;
END $$;
REVOKE ALL ON FUNCTION retain_a2a_handle() FROM PUBLIC;
CREATE TRIGGER retain_remote BEFORE DELETE ON operation FOR EACH ROW EXECUTE FUNCTION retain_a2a_handle();

CREATE TABLE a2a_artifact (
    operation_id bigint REFERENCES operation ON DELETE CASCADE,
    ordinal integer CHECK (ordinal > 0),
    name nonempty NOT NULL,
    media_type nonempty NOT NULL,
    content bytea NOT NULL CHECK (octet_length(content)<=1048576),
    PRIMARY KEY(operation_id,ordinal)
);
ALTER TABLE a2a_artifact ENABLE ROW LEVEL SECURITY;
CREATE POLICY linked ON a2a_artifact USING (EXISTS (
    SELECT FROM mcp_trace h WHERE h.operation_id=a2a_artifact.operation_id
));

ALTER POLICY own ON chat_instance USING (EXISTS (
    SELECT FROM conversation c WHERE (c.scope_id,c.conversation_id)=(chat_instance.scope_id,chat_instance.conversation_id)
        AND (c.trial_id IS NULL OR trial_dispatch_role())
));
ALTER POLICY own ON team_budget USING (EXISTS (
    SELECT FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
    WHERE (r.scope_id,r.root_id)=(team_budget.scope_id,team_budget.root_id)
        AND (c.trial_id IS NULL OR trial_dispatch_role())
));

CREATE OR REPLACE FUNCTION guard_trial_task() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE
    conversation_trial bigint;
    resource_trial bigint;
BEGIN
    SELECT c.trial_id INTO STRICT conversation_trial FROM public.conversation c
    JOIN public.root_task r USING(scope_id,conversation_id)
    WHERE (r.scope_id,r.root_id)=(NEW.scope_id,NEW.root_id);
    SELECT x.trial_id INTO STRICT resource_trial FROM public.resource x
    WHERE (x.scope_id,x.resource_id)=(NEW.scope_id,NEW.resource_id);
    IF conversation_trial IS NOT DISTINCT FROM resource_trial THEN
        RETURN NEW;
    END IF;
    IF resource_trial IS NULL AND EXISTS (
        SELECT FROM public.task t JOIN public.supervisor_plan p USING(scope_id,task_id)
        JOIN public.task_role_candidate c USING(scope_id,task_id)
        JOIN public.resource x ON (x.scope_id,x.resource_id)=(t.scope_id,t.resource_id)
        JOIN public.agent_trial_receipt a ON (a.scope_id,a.root_id,a.trial_id)=(t.scope_id,t.root_id,x.trial_id)
        JOIN public.agent_trial_plan plan ON (plan.scope_id,plan.plan_id)=(a.scope_id,a.plan_id)
        WHERE (t.scope_id,t.root_id,t.revision_no,t.stop_epoch)=(NEW.scope_id,NEW.root_id,NEW.revision_no,NEW.stop_epoch)
          AND (c.resource_id,c.version)=(NEW.resource_id,NEW.version)
          AND x.trial_id=conversation_trial AND plan.mode='live' AND plan.expires_at>clock_timestamp()
          AND t.state='running' AND t.due>clock_timestamp()
    ) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'task and resource execution domains differ' USING ERRCODE='23514';
END $$;

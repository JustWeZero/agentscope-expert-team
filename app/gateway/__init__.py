"""Publish a native expert's output only on the platform, under the current lease."""

from contextlib import contextmanager
from typing import Literal

from agentscope.message import TextBlock
from agentscope.state import AgentState

from app.catalog.presets import load
from app.checkpoints import State
from app.context import background
from app.context import history as context_history
from app.scheduler.queue import execution
from app.tasks.queries import prior_turns
from contracts.models import Blocked, Prompt
from contracts.tasks import Message, Wire


class ModelRequest(Wire):
    kind: Literal["model"]
    message: Message


class Candidate(Wire):
    kind: Literal["candidate"]
    text: Message
    reply_id: str
    agent_state: dict


def verified_state(candidate, expert, request_id, prompt, text, watermark):
    reply = Candidate.model_validate(candidate)
    state = AgentState.model_validate(reply.agent_state)
    message = state.get_reply_message()
    user, assistant = state.context
    if (
        user.role != "user"
        or user.name != "user"
        or len(user.content) != 1
        or not isinstance(user.content[0], TextBlock)
        or user.content[0].text != prompt
        or reply.text != text
        or not message
        or message != assistant
        or message.role != "assistant"
        or state.reply_id != reply.reply_id
        or message.name != expert.name
        or len(message.content) != 1
        or not isinstance(message.content[0], TextBlock)
        or message.content[0].text != text
    ):
        raise ValueError("candidate does not match generation")
    return State(
        agent_state=reply.agent_state,
        agent_name=expert.name,
        reply_id=reply.reply_id,
        context={"request_id": str(request_id)},
        results={},
        pending=[],
        watermark=watermark,
    )


def failure(outcome):
    if outcome in ("context_full", "summary_failed"):
        return outcome
    if outcome in {
        "timeout",
        "transport_unknown",
        "upstream_unknown",
        "ledger_unknown",
        "already_registered",
        "cancelled",
        "interrupted",
        "ledger_conflict",
    }:
        return "model_unknown"
    if outcome in {
        "model_disabled",
        "binding_revoked",
        "execution_revoked",
        "forbidden",
    }:
        return "authorization_changed"
    if outcome in {
        "authentication",
        "rate_limited",
        "upstream_rejected",
        "mode_mismatch",
        "configuration_missing",
        "configuration_changed",
        "credential_unavailable",
        "binding_invalid",
        "definition_changed",
        "pre_send_unavailable",
    }:
        return "model_unavailable"
    return "model_incomplete"


class Turn:
    def __init__(self, db, holder, ticket, broker):
        self.db, self.holder, self.ticket, self.broker = db, holder, ticket, broker
        self.msg = ticket.offer.message
        self.key = (int(self.msg.scope_id), int(self.msg.task_id), self.msg.attempt_no)
        self.epoch = int(ticket.offer.lease_epoch)
        self.compaction = None
        self.history = None
        self.priority = None
        self.instance_id = None
        self.has_sources = False
        self.decision = None
        self.delivery = None
        self.summary_inputs = ()
        self.deferred = False
        self.stopped = False
        self.delegated = False
        self.files: dict[str, bytes] = {}

    @contextmanager
    def authorized(self):
        with execution(self.db, self.holder, self.ticket) as scope:
            if self.has_sources:
                from app.goals.runtime import require

                require(self.db, scope.scope_id, int(self.msg.root_id))
            if self.summary_inputs:
                from app.team.summary import verify

                verify(self)
            yield scope

    def _initial(self, scope):
        row = self.db.execute(
            """SELECT message,effort,conversation_id,context_limit,to_regclass('input_draft') IS NOT NULL,
                      to_jsonb(root_task)->>'instance_id',to_regclass('goal_origin') IS NOT NULL,
                      to_regclass('instance_digest') IS NOT NULL FROM revision
               JOIN root_task USING(scope_id,root_id,revision_no)
               JOIN model_binding USING(scope_id)
               WHERE scope_id=%s AND root_id=%s AND revision_no=%s AND binding_ref=%s
                 AND %s=(SELECT min(a.task_id) FROM task a WHERE
                     (a.scope_id,a.root_id,a.revision_no)=(root_task.scope_id,root_task.root_id,root_task.revision_no))""",
            (
                scope.scope_id,
                int(self.msg.root_id),
                self.msg.revision_no,
                self.msg.binding_ref,
                self.key[1],
            ),
        ).fetchone()
        if not row:
            return self._delegation(), False, False
        if not row[0]:
            raise Blocked("binding_invalid")
        (
            message,
            effort,
            conversation_id,
            self.limit,
            inputs,
            instance,
            goals,
            managed,
        ) = row
        self.instance_id = int(instance) if instance else None
        if managed and self.instance_id is not None:
            self.scope = scope
            self.history = context_history.read(
                self.db,
                scope.scope_id,
                self.instance_id,
                int(self.msg.resource_id),
                self.msg.version,
                int(self.msg.root_id),
            )
            delta = self.history.delta
            self.roots = [root for root, *_ in delta]
            prompt = Prompt(
                step_no=1,
                request_no=1,
                purpose="initial",
                message=message,
                effort=effort,
                history=[(q, a) for _, _, q, a in delta],
                summary=self.history.summary,
            )
            return prompt, inputs, goals
        cached = self.db.execute(
            """SELECT cs.through_root,cs.body FROM context_summary cs
               JOIN root_task r USING(scope_id,root_id)
               JOIN task t USING(scope_id,root_id,revision_no)
               WHERE cs.scope_id=%s AND r.conversation_id=%s AND cs.root_id<%s
                 AND r.state='done' AND t.resource_id=%s AND t.version=%s
                 AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                      (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
                 AND (%s::bigint IS NULL OR (to_jsonb(r)->>'instance_id')::bigint=%s)
               ORDER BY cs.root_id DESC LIMIT 1""",
            (
                scope.scope_id,
                conversation_id,
                int(self.msg.root_id),
                int(self.msg.resource_id),
                self.msg.version,
                self.instance_id,
                self.instance_id,
            ),
        ).fetchone()
        through, summary = cached or (0, None)
        history = prior_turns(
            self.db,
            scope.scope_id,
            conversation_id,
            int(self.msg.root_id),
            int(self.msg.resource_id),
            self.msg.version,
            after=through,
            instance_id=self.instance_id,
        )
        completed = [t for t in history if t.state == "done" and t.message and t.answer]
        self.roots = [int(t.root_id) for t in completed]
        prompt = Prompt(
            step_no=1,
            request_no=1,
            purpose="initial",
            message=message,
            effort=effort,
            history=[(t.message, t.answer) for t in completed],
            summary=summary,
        )
        return prompt, inputs, goals

    def compact_later(self, priority):
        if (
            self.history
            and not self.compaction
            and self.priority not in (priority, "urgent")
        ):
            self.priority = priority
            background.submit(self.db, self.scope, self.history, self.limit, priority)

    def _delegation(self):
        if not self.db.execute("SELECT to_regclass('delegated_tools')").fetchone()[0]:
            raise Blocked("binding_invalid")
        assignment = self.db.execute(
            """SELECT d.instruction,p.instance_id,b.context_limit
               FROM task_tool_policy p JOIN delegated_tools d
                 ON (d.scope_id,d.target_id,d.source_id)=(p.scope_id,p.task_id,p.source_id)
               JOIN model_binding b ON b.scope_id=p.scope_id
               WHERE (p.scope_id,p.task_id,p.attempt_no)=(%s,%s,%s)
                 AND b.binding_ref=%s AND p.admitted AND d.instruction IS NOT NULL
                 AND d.candidate=jsonb_build_object('id',p.candidate_id::text,'version',p.version,'origin',p.origin)""",
            (*self.key, self.msg.binding_ref),
        ).fetchone()
        if not assignment:
            raise Blocked("binding_invalid")
        instruction, self.instance_id, self.limit = assignment
        self.delegated = True
        self.roots = []
        return Prompt(step_no=1, request_no=1, purpose="initial", message=instruction)

    def read(self):
        with self.authorized() as scope:
            expert, _ = load(self.db, scope, self.msg, self.broker)
            prompt, inputs, goals = self._initial(scope)
            from app.tools import declarations, visible

            self.tools = visible(self.db, scope, expert, self.msg)
            if self.tools:
                prompt = prompt.model_copy(update={"tools": declarations(self.tools)})
            if self.instance_id is not None and self.msg.attempt_no > 1:
                from app.instances.guidance import sealed

                retry = self.db.execute(
                    """SELECT retry.request_id,m.request_no FROM instance_retry retry JOIN model_call m USING(request_id)
                       WHERE (retry.scope_id,retry.task_id,retry.attempt_no)=(%s,%s,%s)""",
                    self.key,
                ).fetchone()
                if retry:
                    prompt = prompt.model_copy(
                        update={
                            "request_no": retry[1] + 1,
                            "retry_of": retry[0],
                            "guides": sealed(self.db, retry[0]),
                        }
                    )
            if not inputs:
                return expert, prompt
            from app.conversations import files

            attachments = files.references(self.db, self.msg)
            documents, selected = (), []
            if goals:
                from app.goals.runtime import references

                documents, selected = references(
                    self.db, scope.scope_id, int(self.msg.root_id)
                )
                self.has_sources = bool(documents or selected)
        if attachments or selected or documents:
            inputs = attachments + selected
            data = (
                files.materialize(inputs) if inputs else {"images": (), "documents": ()}
            )
            data["documents"] = documents + data["documents"]
            with self.authorized() as scope:
                if files.references(self.db, self.msg) != attachments:
                    raise Blocked("binding_invalid")
                if data["images"]:
                    from app.models.modalities import supports_images

                    if not supports_images(
                        self.db, scope.scope_id, self.msg.resource_id, self.msg.version
                    ):
                        raise Blocked("unsupported_image")
            prompt = Prompt.model_validate({**prompt.model_dump(), **data})
        if not self.delegated and self.instance_id is not None:
            from app.team.decision import prepare

            with self.authorized():
                prompt = prepare(self, prompt)
        return expert, prompt

    def _record(
        self, kind, body=None, reason=None, request_id=None, *, step=None, call_id=None
    ):
        if reason == "budget_exhausted":
            self.db.execute(
                """WITH added AS (
                   INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind,step_no,remaining_steps,remaining_ms)
                   SELECT %s,%s,%s,%s,%s,coalesce((SELECT step_no+1 FROM current_checkpoint c
                     WHERE c.scope_id=b.scope_id AND c.task_id=b.task_id AND c.call_path='root'
                       AND c.attempt_no=%s),1),max_steps-used,
                     greatest(0,active_ms-extract(epoch FROM clock_timestamp()-started_at)*1000)::int
                   FROM execution_budget b WHERE scope_id=%s AND task_id=%s
                   RETURNING scope_id,task_id,attempt_no,event_id
                ) INSERT INTO expert_output(scope_id,task_id,attempt_no,event_id,failure)
                  SELECT added.*,%s FROM added""",
                (
                    *self.key,
                    self.epoch,
                    kind,
                    self.msg.attempt_no,
                    *self.key[:2],
                    reason,
                ),
            )
            return
        if step:
            event = self.db.execute(
                """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind,step_no,call_id,ordinal)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,0) RETURNING event_id""",
                (*self.key, self.epoch, kind, step, call_id),
            ).fetchone()[0]
            if body:
                self.db.execute(
                    "INSERT INTO expert_output(scope_id,task_id,attempt_no,event_id,body) VALUES(%s,%s,%s,%s,%s)",
                    (*self.key, event, body),
                )
            return
        self.db.execute(
            """WITH added AS (
              INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
              VALUES (%s,%s,%s,%s,%s) RETURNING scope_id,task_id,attempt_no,event_id
            ) INSERT INTO expert_output(scope_id,task_id,attempt_no,event_id,body,failure,final_request_id)
              SELECT added.*,%s,%s,%s FROM added""",
            (*self.key, self.epoch, kind, body, reason, request_id),
        )

    def reasoning(self, part):
        if self.decision:
            return
        with self.authorized() as scope:
            load(self.db, scope, self.msg, self.broker)
            self._record("expert.reasoning", part)

    def progress(self, frame):
        if self.decision:
            return
        if (
            frame.is_last
            or len(frame.content) != 1
            or not isinstance(frame.content[0], TextBlock)
        ):
            raise ValueError("not a text delta")
        with self.authorized() as scope:
            load(self.db, scope, self.msg, self.broker)
            self._record("expert.delta", frame.content[0].text)

    def publish(self, scope, *, request_id=None, answer=None, reason=None):
        if reason is None:
            load(self.db, scope, self.msg, self.broker)
            if (
                not answer
                or not self.db.execute(
                    """SELECT 1 FROM model_call m JOIN current_checkpoint c
                       USING(scope_id,task_id,attempt_no,call_path,step_no,request_id,response_hash)
                       WHERE (m.scope_id,m.task_id,m.attempt_no,m.revision_no)=(%s,%s,%s,%s)
                       AND m.request_id=%s AND m.outcome='completed'
                       AND m.purpose<>'summary' AND c.call_path='root' AND c.reply_id IS NOT NULL
                       AND c.response_hash=sha256(convert_to(%s,'UTF8'))""",
                    (*self.key, self.msg.revision_no, request_id, answer),
                ).fetchone()
            ):
                raise PermissionError
            if self.decision:
                from app.team.decision.commit import commit
                from app.identity import Rejected

                try:
                    action = commit(self, request_id, answer)
                except Rejected as exc:
                    raise Blocked("binding_revoked") from exc
                if action == "waiting":
                    self.deferred = True
                    return
                if action == "stop":
                    self.stopped = True
                    self._record("task.failed", reason="budget_exhausted")
                    self.close("failed")
                    return
                if self.delivery and self.delivery.gaps:
                    from app.team.delivery import seal

                    self._record("task.failed", reason="model_incomplete")
                    seal(self)
                    self.close("failed", root_state=self.delivery.state)
                    return
            if self.delegated:
                from app.tasks.edges import defer

                if defer(self):
                    self.deferred = True
                    return
            if self.compaction and (
                not self.history
                or context_history.publish(self.db, self.history, *self.compaction[:2])
            ):
                self.db.execute(
                    """INSERT INTO context_summary(scope_id,root_id,through_root,body,request_id)
                       VALUES(%s,%s,%s,%s,%s)""",
                    (scope.scope_id, int(self.msg.root_id), *self.compaction),
                )
            state = "done"
        else:
            state = "failed"
        self._record("task." + state, answer, reason, request_id)
        if self.delivery:
            from app.team.delivery import seal

            seal(self)
        self.close(state)

    def close(self, state, *, root_state=None):
        if (
            self.db.execute(
                """UPDATE task SET state=%s,holder=NULL,due=NULL,claimed_at=NULL
                   WHERE (scope_id,task_id,attempt_no,lease_epoch)=(%s,%s,%s,%s)
                   AND state='running' AND due>clock_timestamp()""",
                (state, *self.key, self.epoch),
            ).rowcount
            != 1
        ):
            raise PermissionError
        self.db.execute(
            """UPDATE root_task r SET state=%s WHERE (r.scope_id,r.root_id)=(%s,%s)
               AND %s=(SELECT min(t.task_id) FROM task t
                   WHERE (t.scope_id,t.root_id,t.revision_no)=(r.scope_id,r.root_id,r.revision_no))""",
            (root_state or state, self.key[0], int(self.msg.root_id), self.key[1]),
        )

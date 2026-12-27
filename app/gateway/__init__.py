"""Publish a native expert's output only on the platform, under the current lease."""

from typing import Literal

from agentscope.message import TextBlock
from agentscope.state import AgentState

from app.catalog.presets import load
from app.checkpoints import State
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

    def authorized(self):
        return execution(self.db, self.holder, self.ticket)

    def read(self):
        with self.authorized() as scope:
            expert, _ = load(self.db, scope, self.msg, self.broker)
            row = self.db.execute(
                """SELECT message,input_hash,effort,conversation_id,context_limit FROM revision
                   JOIN root_task USING(scope_id,root_id,revision_no)
                   JOIN model_binding USING(scope_id)
                   WHERE scope_id=%s AND root_id=%s AND revision_no=%s AND binding_ref=%s""",
                (
                    scope.scope_id,
                    int(self.msg.root_id),
                    self.msg.revision_no,
                    self.msg.binding_ref,
                ),
            ).fetchone()
            if not row or not row[0]:
                raise Blocked("binding_invalid")
            message, digest, effort, conversation_id, self.limit = row
            cached = self.db.execute(
                """SELECT cs.through_root,cs.body FROM context_summary cs
                   JOIN root_task r USING(scope_id,root_id)
                   JOIN task t USING(scope_id,root_id,revision_no)
                   WHERE cs.scope_id=%s AND r.conversation_id=%s AND cs.root_id<%s
                     AND r.state='done' AND t.resource_id=%s AND t.version=%s
                   ORDER BY cs.root_id DESC LIMIT 1""",
                (
                    scope.scope_id,
                    conversation_id,
                    int(self.msg.root_id),
                    int(self.msg.resource_id),
                    self.msg.version,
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
            )
            completed = [
                t for t in history if t.state == "done" and t.message and t.answer
            ]
            self.roots = [int(t.root_id) for t in completed]
            prompt = Prompt(
                step_no=1,
                message=message,
                effort=effort,
                history=[(t.message, t.answer) for t in completed],
                summary=summary,
            )
            return expert, prompt, digest

    def context_event(self, kind):
        with self.authorized() as scope:
            load(self.db, scope, self.msg, self.broker)
            self.db.execute(
                """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
                   VALUES(%s,%s,%s,%s,%s)""",
                (*self.key, self.epoch, kind),
            )

    def _record(self, kind, body=None, reason=None):
        self.db.execute(
            """WITH added AS (
              INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
              VALUES (%s,%s,%s,%s,%s) RETURNING scope_id,task_id,attempt_no,event_id
            ) INSERT INTO expert_output SELECT added.*,%s,%s FROM added""",
            (*self.key, self.epoch, kind, body, reason),
        )

    def reasoning(self, part):
        with self.authorized() as scope:
            load(self.db, scope, self.msg, self.broker)
            self._record("expert.reasoning", part)

    def progress(self, frame):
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
                       USING(scope_id,task_id,attempt_no,step_no,lease_epoch)
                       WHERE (m.scope_id,m.task_id,m.attempt_no,m.lease_epoch)=(%s,%s,%s,%s)
                       AND m.request_id=%s AND m.outcome='completed'
                       AND m.step_no=1 AND c.call_path='root'""",
                    (*self.key, self.epoch, request_id),
                ).fetchone()
            ):
                raise PermissionError
            if self.compaction:
                self.db.execute(
                    """INSERT INTO context_summary(scope_id,root_id,through_root,body)
                       VALUES(%s,%s,%s,%s)""",
                    (scope.scope_id, int(self.msg.root_id), *self.compaction),
                )
            state = "done"
        else:
            state = "failed"
        self._record("task." + state, answer, reason)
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
            "UPDATE root_task SET state=%s WHERE scope_id=%s AND root_id=%s",
            (state, scope.scope_id, int(self.msg.root_id)),
        )

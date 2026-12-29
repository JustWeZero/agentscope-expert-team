"""Durable step intents, immutable manifests, conditional publication and verified reads."""

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from hashlib import sha256
from time import perf_counter_ns
from uuid import UUID, uuid4

from psycopg import Connection

from app.sandbox import Owner
from app.scheduler.queue import checkpoint_query, execution, read_checkpoint
from app.storage import Scope
from contracts.worker import Ticket

from .payload import (
    FORMAT,
    FRAMEWORK,
    Blocked,
    Pending,
    Snapshot,
    State,
    encode,
    payload,
    snapshot,
)
from .store import Store

_reads = ThreadPoolExecutor(5, thread_name_prefix="checkpoint-read")

__all__ = ["Blocked", "Checkpoints", "Pending", "Snapshot", "State", "Store"]


@dataclass(frozen=True)
class _Head:
    step: int
    key: str
    digest: str
    size: int
    input_hash: str
    entries: dict[str, list]
    conversation_id: int


def _prefix(owner: Owner, path: str) -> str:
    return (
        "/".join(
            (
                owner.org_id,
                owner.workspace_id,
                owner.principal_id,
                owner.conversation_id,
                owner.scope_id,
                owner.task_id,
                str(owner.attempt_no),
                path,
            )
        )
        + "/"
    )


def _manifest(owner, path, step, input_hash, entries):
    return encode(
        {
            "format": FORMAT,
            "framework": FRAMEWORK,
            "owner": owner.model_dump(mode="json"),
            "path": path,
            "step": step,
            "input_hash": input_hash,
            "entries": entries,
        }
    )


def _validate(owner, path, head):
    suffix = _prefix(owner, path)
    if (
        not re.fullmatch(
            f"manifest/v1/{suffix}{head.step}/[0-9a-f]{{32}}/{head.digest}", head.key
        )
        or "state" not in head.entries
    ):
        raise Blocked("invalid manifest scope")
    for key, digest, _ in head.entries.values():
        match = re.fullmatch(
            f"data/v1/{suffix}([1-9][0-9]*)/[0-9a-f]{{32}}/{digest}", key
        )
        if not match or int(match[1]) > head.step:
            raise Blocked("invalid object scope")


def _model_result(raw: bytes, request_id: UUID):
    """Derive the receipt from the exact bytes uploaded, never a caller-supplied hash."""
    state = State.model_validate_json(raw)
    if state.context.get("request_id") != str(request_id):
        raise Blocked("wrong model request")
    if (
        "transcript" in state.context
        and state.agent_state is not None
        and "summary" not in state.context
    ):
        from app.gateway.candidate import last_assistant
        from app.models.gateway import assistant_hash

        return request_id, assistant_hash(last_assistant(state)), state.reply_id
    if state.agent_state is None or "summary" in state.context:
        if state.agent_state is not None:
            from app.gateway.candidate import last_assistant

            last_assistant(state)
            if (
                not state.pending
                or not state.receipts
                or not state.context.get("pending_request_id")
            ):
                raise Blocked("missing pending tool result")
        elif state.reply_id:
            raise Blocked("unexpected summary reply")
        text = state.context.get("summary")
        if not isinstance(text, str) or not text.strip():
            raise Blocked("missing summary")
        return request_id, sha256(text.encode()).digest(), None
    else:
        from agentscope.message import TextBlock
        from agentscope.state import AgentState

        reply = AgentState.model_validate(state.agent_state).get_reply_message()
        if (
            not reply
            or reply.role != "assistant"
            or len(reply.content) != 1
            or not isinstance(reply.content[0], TextBlock)
        ):
            raise Blocked("missing model reply")
        text = reply.content[0].text
    return request_id, sha256(text.encode()).digest(), state.reply_id


def blocking_operation_ids(db, key, *, replay_prepared=False):
    unresolved = db.execute(
        """SELECT operation_id FROM operation WHERE (scope_id,task_id)=(%s,%s)
           AND receipt_ref IS NULL ORDER BY operation_id""",
        key,
    ).fetchall()
    ids = [operation_id for (operation_id,) in unresolved]
    if (
        not ids
        or not db.execute("SELECT to_regclass('public.external_job')").fetchone()[0]
    ):
        return ids
    protected_states = ["sending", "unknown"]
    if not replay_prepared:
        protected_states.append("prepared")
    admitted = db.execute(
        """SELECT operation_id FROM external_job WHERE operation_id=ANY(%s)
           AND state<>ALL(%s) AND (state='prepared' OR receipt_id IS NOT NULL)""",
        (ids, protected_states),
    ).fetchall()
    known = {operation_id for (operation_id,) in admitted}
    return [operation_id for operation_id in ids if operation_id not in known]


class Checkpoints:
    """One authenticated caller, one idle database connection, no automatic retries."""

    def __init__(self, db: Connection, holder: UUID, ticket: Ticket, store: Store):
        self.db = db
        self.holder = holder
        self.ticket = ticket.model_copy(deep=True)
        self.store = store
        self.msg = self.ticket.offer.message
        self.key = (int(self.msg.scope_id), int(self.msg.task_id), self.msg.attempt_no)
        self.timings = {}

    def _owner(self, scope, conv=None) -> Owner:
        conv = (
            conv
            or self.db.execute(
                "SELECT conversation_id FROM root_task WHERE scope_id=%s AND root_id=%s",
                (scope.scope_id, int(self.msg.root_id)),
            ).fetchone()[0]
        )
        return Owner.from_dispatch(
            self.msg,
            org_id=str(scope.org_id),
            workspace_id=str(scope.workspace_id),
            principal_id=str(scope.principal_id),
            conversation_id=str(conv),
            instance_id=self.msg.task_id,
        )

    def _head(self, path) -> _Head | None:
        return self._parse(
            self.db.execute(*checkpoint_query(self.msg, path)).fetchone()
        )

    @staticmethod
    def _parse(row):
        if not row:
            return None
        if row[-2:] != (FORMAT, FRAMEWORK) or not row[5]:
            raise Blocked("incompatible checkpoint")
        return _Head(*row[:-2])

    def begin(
        self,
        step: int,
        input_hash: bytes,
        path: str = "root",
        *,
        on_begin: Callable[[Scope], None] | None = None,
    ) -> bool:
        """Only True means newly dispatched. On False inspect the original operation ledger."""
        if (
            type(step) is not int
            or not 1 <= step <= 2**31 - 1
            or not re.fullmatch("[A-Za-z0-9_-]{1,64}", path)
        ):
            raise ValueError("invalid step")
        if not isinstance(input_hash, bytes) or len(input_hash) != 32:
            raise ValueError("expected SHA-256 bytes")
        ident = (*self.key, path, step)
        verified = self._verified(path)[0] if step > 1 else None
        with execution(self.db, self.holder, self.ticket) as scope:
            row = self.db.execute(
                "SELECT input_hash FROM step WHERE scope_id=%s AND task_id=%s AND attempt_no=%s AND call_path=%s AND step_no=%s",
                ident,
            ).fetchone()
            if row:
                if row[0] != input_hash:
                    raise Blocked("step input changed")
                return False
            if step > 1:
                if (
                    not verified
                    or verified.step != step - 1
                    or self._head(path) != verified
                ):
                    raise Blocked("no verified predecessor")
                count = self.db.execute(
                    """UPDATE outbox b SET consumed_at=clock_timestamp()
                    FROM current_checkpoint c JOIN event e USING(scope_id,task_id,attempt_no,event_id)
                    WHERE c.scope_id=%s AND c.task_id=%s AND c.attempt_no=%s AND c.call_path=%s AND c.step_no=%s
                      AND e.kind='step.completed' AND e.lease_epoch=c.lease_epoch
                      AND (b.scope_id,b.task_id,b.attempt_no,b.event_id)=(c.scope_id,c.task_id,c.attempt_no,c.event_id)
                      AND b.action='step.next' AND b.action_version=%s AND b.consumed_at IS NULL""",
                    (*self.key, path, step - 1, f"v1:{path}:{step}"),
                ).rowcount
                if count != 1:
                    raise Blocked("no next step")
            self.db.execute(
                "INSERT INTO step VALUES(%s,%s,%s,%s,%s,%s)", (*ident, input_hash)
            )
            if on_begin:
                on_begin(scope)
            return True

    def _verified(
        self, path, *, summary_id=None
    ) -> tuple[_Head | None, Snapshot | None]:
        if not re.fullmatch("[a-zA-Z0-9_-]{1,64}", path):
            raise ValueError("invalid call path")
        scope, row = read_checkpoint(
            self.db, self.holder, self.ticket, path, summary_id=summary_id
        )
        head = self._parse(row)
        if head is None:
            return None, None
        owner = self._owner(scope, head.conversation_id)
        _validate(owner, path, head)
        # The authenticated DB edges pin every byte independently of the bucket
        # manifest. Read them together, then verify exact manifest agreement.
        futures = {
            k: _reads.submit(self.store.get, *entry)
            for k, entry in sorted(head.entries.items(), key=lambda item: -item[1][2])
        }
        manifest = _reads.submit(self.store.get, head.key, head.digest, head.size)
        wait([manifest, *futures.values()])
        if manifest.result() != _manifest(
            owner, path, head.step, head.input_hash, head.entries
        ):
            raise Blocked("manifest differs from committed references")
        objects = {k: f.result() for k, f in futures.items()}
        try:
            result = snapshot(owner, head.step, objects, head.entries)
        except (KeyError, ValueError, TypeError):
            raise Blocked("invalid checkpoint payload") from None
        return head, result

    def restore(self, path: str = "root") -> Snapshot | None:
        head, result = self._verified(path)
        _, row = read_checkpoint(self.db, self.holder, self.ticket, path)
        if head != self._parse(row):
            raise Blocked("concurrent checkpoint")
        return result

    def summary(self, request_id: UUID, response_hash: bytes, step: int) -> str:
        """Read a sealed summary by its original request, never an older recovery head."""
        head, saved = self._verified("root", summary_id=request_id)
        _, row = read_checkpoint(
            self.db, self.holder, self.ticket, "root", summary_id=request_id
        )
        if not saved or head != self._parse(row) or saved.step != step:
            raise Blocked("missing summary checkpoint")
        value = saved.state.context.get("summary")
        if (
            saved.state.context.get("request_id") != str(request_id)
            or not isinstance(value, str)
            or sha256(value.encode()).digest() != response_hash
        ):
            raise Blocked("unverified summary")
        return value

    def save(
        self,
        step: int,
        files: dict[str, bytes],
        state: State,
        path: str = "root",
        *,
        request_id: UUID | None = None,
        on_publish: Callable[[Scope], None] | None = None,
    ) -> bool:
        """Return True for the winner, False for an identical committed replay."""
        if (
            type(step) is not int
            or step <= 0
            or not re.fullmatch("[a-zA-Z0-9_-]{1,64}", path)
        ):
            raise ValueError("invalid step")
        start = perf_counter_ns()
        self.timings = {}
        data = payload(files, state)
        receipt = (
            _model_result(data["state"], request_id)
            if request_id is not None
            else (None, None, None)
        )
        contents = {
            name: [sha256(body).hexdigest(), len(body)] for name, body in data.items()
        }
        ident = (*self.key, path, step)
        with execution(self.db, self.holder, self.ticket) as scope:
            row = self.db.execute(
                "SELECT input_hash FROM step WHERE scope_id=%s AND task_id=%s AND attempt_no=%s AND call_path=%s AND step_no=%s",
                ident,
            ).fetchone()
            if not row:
                raise Blocked("step not started")
            previous = self._head(path)
            owner = self._owner(scope, previous.conversation_id if previous else None)
            if previous:
                _validate(owner, path, previous)
            if (previous.step if previous else 0) != step - 1:
                return self._replayed(previous, step, contents)
            prefix = _prefix(owner, path) + f"{step}/{uuid4().hex}/"
            entries = {}
            writes = {}
            for name, (digest, size) in contents.items():
                old = previous.entries.get(name) if previous else None
                if old and old[1:] == [digest, size]:
                    entries[name] = old
                else:
                    key = "data/v1/" + prefix + digest
                    entries[name] = [key, digest, size]
                    writes[key] = data[name]
            body = _manifest(owner, path, step, row[0].hex(), entries)
            digest = sha256(body).digest()
            manifest_key = "manifest/v1/" + prefix + digest.hex()
            self.db.execute(
                "INSERT INTO checkpoint_upload(object_key,scope_id) SELECT unnest(%s::text[]),%s",
                ([*writes, manifest_key], scope.scope_id),
            )
        upload = perf_counter_ns()
        for key, content in writes.items():
            self.store.put(key, content)
        checks = [
            _reads.submit(self.store.get, *entry)
            for entry in sorted(entries.values(), key=lambda entry: -entry[2])
        ]
        wait(checks)
        for check in checks:
            check.result()
        del checks
        self.store.put(manifest_key, body)
        self.store.get(manifest_key, digest.hex(), len(body))
        commit = perf_counter_ns()
        with execution(self.db, self.holder, self.ticket) as current_scope:
            current = self._head(path)
            if current != previous:
                return self._replayed(current, step, contents)
            if blocking_operation_ids(self.db, self.key[:2]):
                raise Blocked("unresolved external operation")
            self._publish(
                ident, entries, writes, manifest_key, digest, len(body), receipt
            )
            if on_publish is not None:
                on_publish(current_scope)
        self.timings = {
            "start_ns": start,
            "upload_ns": upload,
            "commit_ns": commit,
            "done_ns": perf_counter_ns(),
        }
        return True

    @staticmethod
    def _replayed(current, step, contents):
        if (
            current
            and current.step == step
            and {k: v[1:] for k, v in current.entries.items()} == contents
        ):
            return False
        raise Blocked("step content or predecessor changed")

    def _publish(self, ident, entries, writes, manifest, digest, size, receipt):
        db = self.db
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO stored_object VALUES(%s,%s,%s,%s,%s)",
                [
                    (*self.key[:2], key, len(content), sha256(content).digest())
                    for key, content in writes.items()
                ],
            )
            cur.executemany(
                "INSERT INTO object_ref VALUES(%s,%s,%s,%s,%s,%s,%s)",
                [(*ident, name, entry[0]) for name, entry in entries.items()],
            )
        epoch = int(self.ticket.offer.lease_epoch)
        event = db.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,kind,lease_epoch)
            VALUES(%s,%s,%s,'step.completed',%s) RETURNING event_id""",
            (*self.key, epoch),
        ).fetchone()[0]
        db.execute(
            """INSERT INTO checkpoint(scope_id,task_id,attempt_no,call_path,step_no,lease_epoch,
               manifest_key,bytes,sha256,format_version,framework_version,event_id,
               request_id,response_hash,reply_id)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (*ident, epoch, manifest, size, digest, FORMAT, FRAMEWORK, event, *receipt),
        )
        db.execute(
            """INSERT INTO outbox(scope_id,task_id,attempt_no,action,action_version,event_id)
              VALUES(%s,%s,%s,'step.next',%s,%s)""",
            (*self.key, f"v1:{ident[3]}:{ident[4] + 1}", event),
        )

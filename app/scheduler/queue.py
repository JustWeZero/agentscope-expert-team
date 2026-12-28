"""Dispatch and lease transactions for the trusted scheduler."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Literal, NamedTuple
from uuid import UUID

from psycopg import Connection, Cursor
from psycopg.errors import CheckViolation
from psycopg.pq import TransactionStatus

from app.storage import Lease, Scope, lock_lease, scoped
from app.team import budget
from contracts.tasks import ExecutionMessage
from contracts.worker import Offer, SandboxGrant, Ticket


class _Current(NamedTuple):
    message: ExecutionMessage
    epoch: int
    due: datetime | None
    conversation_id: int
    eligible_at: datetime


def _scope(db: Connection, scope_id: str) -> Scope:
    row = db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id
           FROM scheduler_scope WHERE scope_id=%s""",
        (int(scope_id),),
    ).fetchone()
    if not row:
        raise PermissionError
    return Scope(*row)


def _lock_slot(db: Connection, scope: Scope, holder: UUID, task: int) -> None:
    row = db.execute(
        """SELECT run_limit FROM queue_policy
           WHERE org_id=%s AND workspace_id=%s FOR UPDATE""",
        (scope.org_id, scope.workspace_id),
    ).fetchone()
    if not row:
        raise PermissionError
    (run_limit,) = row
    if not db.execute(
        """SELECT x.holder FROM executor x JOIN queue_policy p USING(isolation)
           WHERE x.holder=%s AND p.org_id=%s AND p.workspace_id=%s
             AND executor_compatible(x,p) AND x.expires_at>clock_timestamp()
             AND x.agent_ready=EXISTS (
                 SELECT FROM task JOIN execution_binding USING(scope_id,resource_id,version)
                 WHERE scope_id=%s AND task_id=%s)
           FOR UPDATE OF x""",
        (holder, scope.org_id, scope.workspace_id, scope.scope_id, task),
    ).fetchone():
        raise PermissionError
    busy, running = db.execute(
        """SELECT count(*) FILTER (WHERE holder=%s),
                  count(*) FILTER (WHERE org_id=%s AND workspace_id=%s)
           FROM active_leases""",
        (str(holder), scope.org_id, scope.workspace_id),
    ).fetchone()
    if busy or running >= run_limit:
        raise PermissionError


def _current_query(db: Connection, scope_id: int, task_id: int, owned: bool) -> Cursor:
    return db.execute(
        """
        SELECT t.root_id,t.revision_no,t.attempt_no,t.stop_epoch,b.event_id,
               b.action_version,t.resource_id,t.version,v.binding_ref,t.lease_epoch,
               t.due,r.conversation_id,coalesce(t.due,t.ready_at)
        FROM task t JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
        JOIN attempt a USING(scope_id,task_id,attempt_no)
        JOIN outbox b USING(scope_id,task_id,attempt_no)
        JOIN event e USING(scope_id,task_id,attempt_no,event_id)
        JOIN resource_version v USING(scope_id,resource_id,version)
        WHERE t.scope_id=%s AND t.task_id=%s AND r.state='active'
          AND v.revoked_at IS NULL AND b.action='dispatch' AND e.kind='task.submitted'
          AND b.action_version=concat('v1:',t.revision_no,':',t.stop_epoch)
          AND ((t.state='ready' AND NOT %s AND b.consumed_at IS NULL
                AND t.ready_at<=clock_timestamp())
            OR (t.state='running' AND b.consumed_at IS NOT NULL
                AND (t.due>clock_timestamp())=%s))
        FOR UPDATE OF t SKIP LOCKED FOR UPDATE OF r FOR SHARE OF v
        """,
        (scope_id, task_id, owned, owned),
    )


def _current(
    db: Connection, scope: Scope, task_id: int, *, owned: bool = False
) -> _Current:
    cursor = _current_query(db, scope.scope_id, task_id, owned)
    return _read_current(cursor, scope, task_id)


def _read_current(cursor: Cursor, scope: Scope, task_id: int) -> _Current:
    row = cursor.fetchone()
    if not row:
        raise PermissionError
    (
        root,
        rev,
        attempt,
        stop,
        event,
        action_version,
        resource,
        ver,
        binding,
        epoch,
        due,
        conversation_id,
        eligible_at,
    ) = row
    message = ExecutionMessage(
        v=1,
        scope_id=str(scope.scope_id),
        root_id=str(root),
        revision_no=rev,
        task_id=str(task_id),
        attempt_no=attempt,
        stop_epoch=str(stop),
        event_id=str(event),
        action="dispatch",
        action_version=action_version,
        resource_id=str(resource),
        version=ver,
        binding_ref=binding,
    )
    return _Current(message, epoch, due, conversation_id, eligible_at)


def _check_deadline(
    db: Connection, scope: Scope, holder: UUID, task: int, due: datetime | None = None
) -> tuple[str, float]:
    row = db.execute(
        """SELECT x.isolation,least(x.expires_at, %s::timestamptz)-clock_timestamp()
           FROM executor x JOIN queue_policy p USING(isolation)
           WHERE x.holder=%s AND p.org_id=%s AND p.workspace_id=%s AND executor_compatible(x,p)
             AND x.agent_ready=EXISTS (
                 SELECT FROM task JOIN execution_binding USING(scope_id,resource_id,version)
                 WHERE scope_id=%s AND task_id=%s)""",
        (due, holder, scope.org_id, scope.workspace_id, scope.scope_id, task),
    ).fetchone()
    if not row or row[1] <= timedelta():
        raise PermissionError
    return row[0], row[1].total_seconds()


def _event_key(offer: Offer, kind: str) -> tuple:
    msg = offer.message
    return (
        int(msg.scope_id),
        int(msg.task_id),
        msg.attempt_no,
        int(offer.lease_epoch),
        kind,
    )


def _event(
    db: Connection, offer: Offer, kind: str, *, eligible_at: datetime | None = None
) -> bool:
    return bool(
        db.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind,dispatch_eligible_at)
           VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (*_event_key(offer, kind), eligible_at),
        ).rowcount
    )


def _recorded(db: Connection, offer: Offer, kind: str) -> bool:
    return bool(
        db.execute(
            """SELECT 1 FROM event WHERE scope_id=%s AND task_id=%s AND attempt_no=%s
           AND lease_epoch=%s AND kind=%s""",
            _event_key(offer, kind),
        ).fetchone()
    )


def _budget_allows_claim(db, scope_id, task_id):
    status = budget.clock_status(db, scope_id, task_id)
    if not status or status[0] is None:
        return True
    if status[0] in budget.STOP_REASONS:
        budget.expire(db, scope_id, task_id)
    return False


def scan(db: Connection, holder: UUID) -> Offer | None:
    candidates = db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id,task_id
           FROM scheduler_candidates JOIN queue_policy USING(org_id,workspace_id)
           JOIN executor x USING(isolation)
           LEFT JOIN (SELECT org_id,workspace_id,count(*) AS running FROM active_leases
                      GROUP BY org_id,workspace_id) slots USING(org_id,workspace_id)
           WHERE action='dispatch' AND x.holder=%s AND executor_compatible(x,queue_policy)
             AND x.expires_at>statement_timestamp() AND x.agent_ready=requires_agent
             AND coalesce(running,0)<run_limit
             AND NOT EXISTS (SELECT FROM active_leases WHERE holder=%s)
           ORDER BY priority DESC,eligible_at,task_id""",
        (holder, str(holder)),
    ).fetchall()
    for s, org, workspace, principal, task in candidates:
        scope = Scope(s, org, workspace, principal)
        try:
            with scoped(db, scope):
                _lock_slot(db, scope, holder, task)
                current = _current(db, scope, task)
                if not _budget_allows_claim(db, scope.scope_id, task):
                    continue
                offer = Offer(
                    message=current.message, lease_epoch=str(current.epoch + 1)
                )
                if not _recorded(db, offer, "task.transmitted"):
                    _event(
                        db, offer, "task.transmitted", eligible_at=current.eligible_at
                    )
                _check_deadline(db, scope, holder, task)
                return offer
        except PermissionError:
            continue
    return None


def claim(
    db: Connection, holder: UUID, offer: Offer, duration: timedelta
) -> Ticket | None:
    msg = offer.message
    try:
        scope = _scope(db, msg.scope_id)
        with scoped(db, scope):
            _lock_slot(db, scope, holder, int(msg.task_id))
            current = _current(db, scope, int(msg.task_id))
            if (
                current.message != msg
                or current.epoch + 1 != int(offer.lease_epoch)
                or not _recorded(db, offer, "task.transmitted")
            ):
                return None
            if not _budget_allows_claim(db, scope.scope_id, int(msg.task_id)):
                return None
            if current.due is None:
                count = db.execute(
                    """UPDATE outbox SET consumed_at=clock_timestamp()
                       WHERE scope_id=%s AND task_id=%s AND attempt_no=%s AND action='dispatch'
                         AND action_version=%s AND event_id=%s AND consumed_at IS NULL""",
                    (
                        scope.scope_id,
                        int(msg.task_id),
                        msg.attempt_no,
                        msg.action_version,
                        int(msg.event_id),
                    ),
                ).rowcount
                if count != 1:
                    raise PermissionError
            due = db.execute(
                """UPDATE task SET state='running',holder=%s,lease_duration=%s,
                          lease_epoch=lease_epoch+1 WHERE scope_id=%s AND task_id=%s RETURNING due""",
                (str(holder), duration, scope.scope_id, int(msg.task_id)),
            ).fetchone()[0]
            if not _event(db, offer, "task.claimed"):
                raise PermissionError
            _check_deadline(db, scope, holder, int(msg.task_id), due)
            return Ticket(offer=offer, holder=holder)
    except CheckViolation as error:
        if error.diag.constraint_name == "team_dispatch_budget":
            return None
        # guard_task rechecks eligibility against the database clock. The
        # transaction has rolled back the outbox claim; scan again normally.
        if error.diag.message_primary == "invalid lease" and "guard_task()" in (
            error.diag.context or ""
        ):
            return None
        raise
    except PermissionError:
        return None


def _lock_dispatch(db: Connection, scope_id: int, task_id: int) -> None:
    # Match claim and cancellation: task before root. Wait for an in-flight
    # save here so the SKIP LOCKED dispatch lookup can use a fresh snapshot.
    # Two sibling tasks must not both hold lock_execution's shared root lock
    # before requesting its upgrade in _current_query.
    db.execute(
        """SELECT FROM task t JOIN root_task r USING(scope_id,root_id)
           WHERE t.scope_id=%s AND t.task_id=%s FOR UPDATE OF t,r""",
        (scope_id, task_id),
    )


def _owned(db: Connection, scope: Scope, holder: UUID, ticket: Ticket) -> _Current:
    if holder != ticket.holder:
        raise PermissionError
    offer = ticket.offer
    msg = offer.message
    token = Lease(
        scope.scope_id,
        int(msg.task_id),
        msg.attempt_no,
        msg.revision_no,
        int(msg.stop_epoch),
        int(offer.lease_epoch),
        str(holder),
    )
    _lock_dispatch(db, scope.scope_id, token.task_id)
    lock_lease(db, token)
    current = _current(db, scope, token.task_id, owned=True)
    if current.message != msg or current.epoch != token.lease_epoch:
        raise PermissionError
    return current


def _require_idle(db: Connection, holder: UUID, ticket: Ticket):
    if not db.autocommit or db.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("Execution requires an idle autocommit connection")
    if holder != ticket.holder:
        raise PermissionError


def _fence(db: Connection, holder: UUID, ticket: Ticket, read=None):
    """Queue the same ordered checks for reads and writes.

    A snapshot may enqueue one internal SELECT before synchronization. Never
    return its contents, issue writes or contact object storage until validated.
    """
    msg = ticket.offer.message
    scope_id, task_id = int(msg.scope_id), int(msg.task_id)
    epoch = int(ticket.offer.lease_epoch)
    with db.pipeline():
        db.execute("SELECT set_config('app.scope_id', %s, true)", (msg.scope_id,))
        member = db.execute(
            """SELECT m.scope_id,m.org_id,m.workspace_id,m.principal_id
               FROM membership m JOIN queue_policy p USING(org_id,workspace_id)
               JOIN executor x USING(isolation)
               WHERE m.scope_id=%s AND m.enabled AND x.holder=%s
                 AND x.isolation='sandbox' AND executor_compatible(x,p)
                 AND x.expires_at>clock_timestamp()
               FOR SHARE OF m,x""",
            (scope_id, holder),
        )
        _lock_dispatch(db, scope_id, task_id)
        lease = db.execute(
            "SELECT holder FROM lock_execution(%s,%s)", (scope_id, task_id)
        )
        cursor = _current_query(db, scope_id, task_id, True)
        result = db.execute(*read) if read is not None else None
        # Policy can change while waiting for locks. Recheck isolation in
        # the final snapshot, including on the read-only delivery path.
        started = db.execute(
            """SELECT 1 FROM event e JOIN executor x ON x.holder=%s
               JOIN task t USING(scope_id,task_id,attempt_no)
               JOIN membership m USING(scope_id)
               JOIN queue_policy p USING(org_id,workspace_id)
               WHERE executor_compatible(x,p) AND m.enabled
               AND x.agent_ready=EXISTS (SELECT FROM execution_binding b
                   WHERE (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version))
               AND e.scope_id=%s AND e.task_id=%s AND e.attempt_no=%s
               AND e.lease_epoch=%s AND e.kind='task.started'
               AND least(t.due,x.expires_at)>clock_timestamp()""",
            (holder, scope_id, task_id, msg.attempt_no, epoch),
        )
    row = member.fetchone()
    if not row or lease.fetchone() != (str(holder),) or not started.fetchone():
        raise PermissionError
    scope = Scope(*row)
    current = _read_current(cursor, scope, task_id)
    if current.message != msg or current.epoch != epoch:
        raise PermissionError
    return scope, current, result


def checkpoint_query(
    msg: ExecutionMessage, path: str, *, summary_id: UUID | None = None
):
    table = "current_checkpoint" if summary_id is None else "checkpoint"
    summary = (
        "" if summary_id is None else " AND c.request_id=%s AND c.reply_id IS NULL"
    )
    return (
        f"""SELECT c.step_no,c.manifest_key,encode(c.sha256,'hex'),c.bytes,encode(s.input_hash,'hex'),
              (SELECT jsonb_object_agg(r.logical_name,jsonb_build_array(o.object_key,encode(o.sha256,'hex'),o.bytes))
               FROM object_ref r JOIN stored_object o USING(scope_id,task_id,object_key)
               WHERE (r.scope_id,r.task_id,r.attempt_no,r.call_path,r.step_no)=
                     (c.scope_id,c.task_id,c.attempt_no,c.call_path,c.step_no)),
              (SELECT r.conversation_id FROM root_task r WHERE r.scope_id=c.scope_id AND r.root_id=%s),
              c.format_version,c.framework_version
            FROM {table} c JOIN step s USING(scope_id,task_id,attempt_no,call_path,step_no)
            WHERE scope_id=%s AND task_id=%s AND attempt_no=%s AND call_path=%s{summary}""",
        (int(msg.root_id), int(msg.scope_id), int(msg.task_id), msg.attempt_no, path)
        + (() if summary_id is None else (summary_id,)),
    )


def read_checkpoint(
    db: Connection,
    holder: UUID,
    ticket: Ticket,
    path: str,
    *,
    summary_id: UUID | None = None,
):
    """Read only authorized metadata. A single pipeline Sync closes the implicit
    transaction on the idle autocommit connection. No lock spans an S3 read.
    """
    _require_idle(db, holder, ticket)
    query = checkpoint_query(ticket.offer.message, path, summary_id=summary_id)
    scope, _, cursor = _fence(db, holder, ticket, query)
    return scope, cursor.fetchone()


@contextmanager
def execution(db: Connection, holder: UUID, ticket: Ticket) -> Iterator[Scope]:
    """Authorize one short platform transaction. Pass the authenticated holder separately.

    Never yield control to a provider, object store or worker inside this block.
    The caller must wait for commit before it sends a request or publishes a result.
    """
    _require_idle(db, holder, ticket)
    with db.transaction():
        scope, current, _ = _fence(db, holder, ticket)
        yield scope
        _check_deadline(db, scope, holder, int(current.message.task_id), current.due)


def check(db: Connection, holder: UUID, ticket: Ticket) -> SandboxGrant | None:
    try:
        scope = _scope(db, ticket.offer.message.scope_id)
        with scoped(db, scope):
            current = _owned(db, scope, holder, ticket)
            if not _recorded(db, ticket.offer, "task.started"):
                return None
            isolation, remaining = _check_deadline(
                db, scope, holder, int(current.message.task_id), current.due
            )
            if isolation != "sandbox":
                return None
            return SandboxGrant(
                org_id=str(scope.org_id),
                workspace_id=str(scope.workspace_id),
                principal_id=str(scope.principal_id),
                conversation_id=str(current.conversation_id),
                instance_id=current.message.task_id,
                remaining=remaining,
            )
    except PermissionError:
        return None


def apply(
    db: Connection,
    holder: UUID,
    ticket: Ticket,
    action: Literal["start", "renew", "finish"],
) -> bool:
    offer = ticket.offer
    msg = offer.message
    key = int(msg.scope_id), int(msg.task_id)
    try:
        scope = _scope(db, msg.scope_id)
        with scoped(db, scope):
            current = _owned(db, scope, holder, ticket)
            if action == "start":
                if not _event(db, offer, "task.started"):
                    return False
            elif action == "renew":
                status = budget.clock_status(db, scope.scope_id, key[1])
                if status and status[0] in budget.STOP_REASONS:
                    budget.expire(db, scope.scope_id, key[1])
                    return False
                if not db.execute(
                    """UPDATE task SET due=due WHERE scope_id=%s AND task_id=%s
                       AND due>clock_timestamp()""",
                    key,
                ).rowcount:
                    return False
            elif action == "finish" and _recorded(db, offer, "task.started"):
                # The lifecycle probe cannot certify an expert result. A bound
                # expert or a durable step needs platform validation in P1-13.
                if not db.execute(
                    """UPDATE task t SET state='done', holder=NULL, claimed_at=NULL, due=NULL
                       WHERE t.scope_id=%s AND t.task_id=%s AND t.due>clock_timestamp()
                       AND NOT EXISTS (SELECT FROM execution_binding b
                         WHERE (b.scope_id,b.resource_id,b.version)=(t.scope_id,t.resource_id,t.version))
                       AND NOT EXISTS (SELECT FROM step s
                         WHERE (s.scope_id,s.task_id)=(t.scope_id,t.task_id))""",
                    key,
                ).rowcount:
                    return False
                db.execute(
                    "UPDATE root_task SET state='done' WHERE scope_id=%s AND root_id=%s",
                    (scope.scope_id, int(msg.root_id)),
                )
                if not _event(db, offer, "task.done"):
                    raise PermissionError
            else:
                return False
            _check_deadline(db, scope, holder, key[1], current.due)
            return True
    except CheckViolation as error:
        if error.diag.constraint_name != "team_dispatch_budget":
            raise
        return False
    except PermissionError:
        return False


def expire_budgets(db: Connection) -> int:
    candidates = db.execute("""SELECT scope_id,org_id,workspace_id,principal_id,task_id FROM team_expiry_candidates
         ORDER BY eligible_at,task_id LIMIT 64""").fetchall()
    expired = 0
    for sid, org, workspace, principal, task in candidates:
        try:
            with scoped(db, Scope(sid, org, workspace, principal)):
                expired += budget.expire(db, sid, task)
        except PermissionError:
            continue
    return expired


def consume_cancels(db: Connection) -> int:
    rows = db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id,task_id
           FROM scheduler_candidates WHERE action='cancel' ORDER BY eligible_at,task_id LIMIT 64"""
    ).fetchall()
    consumed = 0
    for s, org, workspace, person, task in rows:
        try:
            with scoped(db, Scope(s, org, workspace, person)):
                consumed += db.execute(
                    """UPDATE outbox b SET consumed_at=clock_timestamp()
                       FROM task t JOIN root_task r USING(scope_id,root_id,revision_no)
                       JOIN event e USING(scope_id,task_id,attempt_no)
                       WHERE t.scope_id=%s AND t.task_id=%s
                         AND t.state='cancelled' AND r.state='cancelled'
                         AND r.stop_epoch=t.stop_epoch+1
                         AND (b.scope_id,b.task_id,b.attempt_no,b.event_id)=
                             (e.scope_id,e.task_id,e.attempt_no,e.event_id)
                         AND e.kind='task.cancelled' AND b.action='cancel'
                         AND b.action_version=concat('v1:',r.revision_no,':',r.stop_epoch)
                         AND b.consumed_at IS NULL""",
                    (s, task),
                ).rowcount
        except PermissionError:
            continue
    return consumed

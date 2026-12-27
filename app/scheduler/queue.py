"""Dispatch and lease transactions for the trusted scheduler."""

from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from psycopg import Connection

from app.storage import Lease, Scope, lock_lease, scoped
from contracts.tasks import ExecutionMessage
from contracts.worker import Offer, Ticket


def _scope(db: Connection, scope_id: str) -> Scope:
    row = db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id
           FROM scheduler_scope WHERE scope_id=%s""",
        (int(scope_id),),
    ).fetchone()
    if not row:
        raise PermissionError
    return Scope(*row)


def _lock_slot(db: Connection, scope: Scope, holder: UUID) -> None:
    row = db.execute(
        """SELECT run_limit FROM queue_policy
           WHERE org_id=%s AND workspace_id=%s AND isolation='probe' FOR UPDATE""",
        (scope.org_id, scope.workspace_id),
    ).fetchone()
    if not row:
        raise PermissionError
    db.execute("SELECT holder FROM executor WHERE holder=%s FOR UPDATE", (holder,))
    busy, running = db.execute(
        """SELECT count(*) FILTER (WHERE holder=%s),
                  count(*) FILTER (WHERE org_id=%s AND workspace_id=%s)
           FROM active_leases""",
        (str(holder), scope.org_id, scope.workspace_id),
    ).fetchone()
    if busy or running >= row[0]:
        raise PermissionError


def _current(
    db: Connection, scope: Scope, task_id: int, *, owned: bool = False
) -> tuple[ExecutionMessage, int, datetime | None]:
    row = db.execute(
        """
        SELECT t.root_id,t.revision_no,t.attempt_no,t.stop_epoch,b.event_id,
               b.action_version,t.resource_id,t.version,v.binding_ref,t.lease_epoch,
               t.due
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
        (scope.scope_id, task_id, owned, owned),
    ).fetchone()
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
    return message, epoch, due


def _check_deadline(
    db: Connection, scope: Scope, holder: UUID, due: datetime | None = None
) -> None:
    valid = db.execute(
        """SELECT 1 FROM executor x JOIN queue_policy p USING(isolation)
           WHERE x.holder=%s AND x.v=1 AND x.capability='direct' AND x.isolation='probe'
             AND p.org_id=%s AND p.workspace_id=%s
             AND least(x.expires_at, %s::timestamptz)>clock_timestamp()""",
        (holder, scope.org_id, scope.workspace_id, due),
    ).fetchone()
    if not valid:
        raise PermissionError


def _event_key(offer: Offer, kind: str) -> tuple:
    msg = offer.message
    return (
        int(msg.scope_id),
        int(msg.task_id),
        msg.attempt_no,
        int(offer.lease_epoch),
        kind,
    )


def _event(db: Connection, offer: Offer, kind: str) -> bool:
    return bool(
        db.execute(
            """INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            _event_key(offer, kind),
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


def scan(db: Connection, holder: UUID) -> Offer | None:
    candidates = db.execute(
        """SELECT scope_id,org_id,workspace_id,principal_id,task_id
           FROM scheduler_candidates JOIN queue_policy USING(org_id,workspace_id)
           LEFT JOIN (SELECT org_id,workspace_id,count(*) AS running FROM active_leases
                      GROUP BY org_id,workspace_id) slots USING(org_id,workspace_id)
           WHERE action='dispatch' AND isolation='probe' AND coalesce(running,0)<run_limit
             AND NOT EXISTS (SELECT FROM active_leases WHERE holder=%s)
           ORDER BY eligible_at,task_id""",
        (str(holder),),
    ).fetchall()
    for s, org, workspace, principal, task in candidates:
        scope = Scope(s, org, workspace, principal)
        try:
            with scoped(db, scope):
                _lock_slot(db, scope, holder)
                msg, epoch, _ = _current(db, scope, task)
                offer = Offer(message=msg, lease_epoch=str(epoch + 1))
                if not _recorded(db, offer, "task.transmitted"):
                    _event(db, offer, "task.transmitted")
                _check_deadline(db, scope, holder)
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
            _lock_slot(db, scope, holder)
            actual, epoch, old_due = _current(db, scope, int(msg.task_id))
            if (
                actual != msg
                or epoch + 1 != int(offer.lease_epoch)
                or not _recorded(db, offer, "task.transmitted")
            ):
                return None
            if old_due is None:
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
            _check_deadline(db, scope, holder, due)
            return Ticket(offer=offer, holder=holder)
    except PermissionError:
        return None


def apply(
    db: Connection,
    holder: UUID,
    ticket: Ticket,
    action: Literal["start", "renew", "finish"],
) -> bool:
    if holder != ticket.holder:
        return False
    offer = ticket.offer
    msg = offer.message
    key = int(msg.scope_id), int(msg.task_id)
    token = Lease(
        *key,
        msg.attempt_no,
        msg.revision_no,
        int(msg.stop_epoch),
        int(offer.lease_epoch),
        str(holder),
    )
    try:
        scope = _scope(db, msg.scope_id)
        with scoped(db, scope):
            lock_lease(db, token)
            actual, epoch, due = _current(db, scope, token.task_id, owned=True)
            if actual != msg or epoch != token.lease_epoch:
                return False
            if action == "start":
                if not _event(db, offer, "task.started"):
                    return False
            elif action == "renew":
                if not db.execute(
                    """UPDATE task SET due=due WHERE scope_id=%s AND task_id=%s
                       AND due>clock_timestamp()""",
                    key,
                ).rowcount:
                    return False
            elif action == "finish" and _recorded(db, offer, "task.started"):
                if not db.execute(
                    """UPDATE task SET state='done', holder=NULL, claimed_at=NULL, due=NULL
                       WHERE scope_id=%s AND task_id=%s AND due>clock_timestamp()""",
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
            _check_deadline(db, scope, holder, due)
            return True
    except PermissionError:
        return False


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

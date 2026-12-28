"""Trusted platform ledger. Adapters receive a single send grant or a read-only query."""

from collections.abc import Callable
from dataclasses import astuple, dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID

from psycopg import Connection

from app.scheduler.queue import execution
from app.storage import Scope, scoped
from contracts.worker import Ticket


@dataclass(frozen=True)
class Binding:
    connection_id: int
    connection_version: int
    remote_identity_version: UUID
    credential_version: UUID
    query_ref: UUID | None


@dataclass(frozen=True)
class Operation:
    scope: Scope
    task_id: int
    business_key: UUID
    operation_id: int
    request_hash: bytes
    binding: Binding


@dataclass(frozen=True)
class Verification:
    """Minimal retained identity for independent post-deletion verification."""

    scope_id: int
    operation_id: int
    binding: Binding


@dataclass(frozen=True)
class Evidence:
    """The adapter must authenticate the peer and verify response fields against the original request."""

    operation: Operation | Verification
    observation: Literal[
        "succeeded", "failed", "remote_cancelled", "accepted", "unknown"
    ]
    receipt_ref: UUID | None = None

    def __post_init__(self):
        if self.observation in ("succeeded", "failed", "remote_cancelled"):
            if not isinstance(self.receipt_ref, UUID) or not self.receipt_ref.int:
                raise ValueError("missing receipt")
        elif (
            self.observation not in ("accepted", "unknown")
            or self.receipt_ref is not None
        ):
            raise ValueError("invalid observation")


@dataclass(frozen=True)
class Record:
    operation: Operation
    observation: str
    receipt_ref: UUID | None
    tracking: str


def issue(
    db: Connection,
    scope: Scope,
    task_id: int,
    business_key: UUID,
    request: bytes,
    binding: Binding,
) -> Operation:
    """Only a trusted accepting service may mint an intent. No INSERT privilege for the scheduler."""
    if type(request) is not bytes:
        raise TypeError("immutable request required")
    digest = sha256(request).digest()
    with scoped(db, scope):
        row = db.execute(
            """INSERT INTO intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
               remote_identity_version,credential_version,query_ref)
            SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s FROM resource_version v JOIN resource USING(scope_id,resource_id)
            WHERE scope_id=%s AND resource_id=%s AND version=%s AND kind='connection' AND revoked_at IS NULL
            RETURNING operation_id""",
            (
                scope.scope_id,
                task_id,
                business_key,
                digest,
                *astuple(binding),
                scope.scope_id,
                binding.connection_id,
                binding.connection_version,
            ),
        ).fetchone()
        if not row:
            raise PermissionError("unavailable connection")
        return Operation(scope, task_id, business_key, row[0], digest, binding)


def _pin(db, scope, task_id, key):
    row = db.execute(
        """SELECT i.operation_id,i.request_hash,i.connection_id,i.connection_version,
              i.remote_identity_version,i.credential_version,i.query_ref
        FROM intent i JOIN resource_version v ON v.scope_id=i.scope_id
            AND v.resource_id=i.connection_id AND v.version=i.connection_version
        WHERE i.scope_id=%s AND i.task_id=%s AND i.business_key=%s AND i.request_hash IS NOT NULL
          AND i.revoked_at IS NULL AND v.revoked_at IS NULL FOR SHARE OF i,v""",
        (scope.scope_id, task_id, key),
    ).fetchone()
    if not row:
        raise PermissionError("no live pinned intent")
    return Operation(scope, task_id, key, row[0], row[1], Binding(*row[2:]))


def _locked(db, op):
    row = db.execute(
        """SELECT o.observation,o.receipt_ref,o.tracking,i.request_hash,o.connection_id,
              o.connection_version,o.remote_identity_version,o.credential_version,o.query_ref
        FROM operation o JOIN intent i USING(scope_id,task_id,business_key,operation_id)
        WHERE scope_id=%s AND task_id=%s AND business_key=%s AND operation_id=%s FOR UPDATE OF o""",
        (op.scope.scope_id, op.task_id, op.business_key, op.operation_id),
    ).fetchone()
    if not row or row[3:] != (op.request_hash, *astuple(op.binding)):
        raise PermissionError("unmatched operation")
    return Record(op, *row[:3])


def read(db: Connection, scope: Scope, operation_id: int) -> Record:
    """Recover the original read-only handle after a process or attempt change."""
    with scoped(db, scope):
        row = db.execute(
            """SELECT o.task_id,o.business_key,i.request_hash,o.connection_id,o.connection_version,
             o.remote_identity_version,o.credential_version,o.query_ref FROM operation o
             JOIN intent i USING(scope_id,task_id,business_key,operation_id)
             WHERE scope_id=%s AND operation_id=%s AND i.request_hash IS NOT NULL""",
            (scope.scope_id, operation_id),
        ).fetchone()
        if not row:
            raise PermissionError("no matching operation")
        return _locked(
            db,
            Operation(scope, row[0], row[1], operation_id, row[2], Binding(*row[3:])),
        )


def _step(db, op, attempt, path, step):
    row = db.execute(
        """SELECT 1 FROM step LEFT JOIN checkpoint USING(scope_id,task_id,attempt_no,call_path,step_no)
        WHERE scope_id=%s AND task_id=%s AND attempt_no=%s AND call_path=%s AND step_no=%s AND manifest_key IS NULL""",
        (op.scope.scope_id, op.task_id, attempt, path, step),
    ).fetchone()
    if not row:
        raise PermissionError("inactive step")


def prepare(
    db: Connection,
    holder: UUID,
    ticket: Ticket,
    business_key: UUID,
    step: int,
    path: str = "root",
) -> Record:
    """Register once, preserving original provenance across retry attempts."""
    msg = ticket.offer.message
    with execution(db, holder, ticket) as scope:
        op = _pin(db, scope, int(msg.task_id), business_key)
        _step(db, op, msg.attempt_no, path, step)
        if not db.execute(
            "SELECT 1 FROM operation WHERE operation_id=%s", (op.operation_id,)
        ).fetchone():
            db.execute(
                """INSERT INTO operation(scope_id,task_id,business_key,operation_id,attempt_no,call_path,step_no,
                connection_id,connection_version,remote_identity_version,credential_version,query_ref,queryable)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    scope.scope_id,
                    op.task_id,
                    business_key,
                    op.operation_id,
                    msg.attempt_no,
                    path,
                    step,
                    *astuple(op.binding),
                    op.binding.query_ref is not None,
                ),
            )
        return _locked(db, op)


def mark_sending(db, scope, msg, operation, step, request, path="root"):
    """Must run inside execution(). Only a committed transition grants one send."""
    op = _pin(db, scope, int(msg.task_id), operation.business_key)
    if op != operation or op.request_hash != sha256(request).digest():
        raise PermissionError("wrong operation or payload")
    _step(db, op, msg.attempt_no, path, step)
    record = _locked(db, op)
    if record.observation != "prepared" or record.tracking != "active":
        return record
    changed = db.execute(
        """UPDATE operation SET observation='sending'
        WHERE operation_id=%s AND observation='prepared' AND tracking='active'""",
        (op.operation_id,),
    ).rowcount
    if changed != 1:
        raise PermissionError("lost send grant")
    return None


def send(
    db: Connection,
    holder: UUID,
    ticket: Ticket,
    operation: Operation,
    step: int,
    request: bytes,
    submit: Callable[[Operation, bytes], Evidence],
    path: str = "root",
    *,
    verifier: Connection | None = None,
) -> Record | None:
    """Only this committed transition authorizes the adapter. Never retry adapter calls."""
    if type(request) is not bytes:
        raise TypeError("immutable request required")
    msg = ticket.offer.message
    with execution(db, holder, ticket) as scope:
        record = mark_sending(db, scope, msg, operation, step, request, path)
        if record is not None:
            return record
    op = operation
    try:
        result = submit(op, request)
    except OSError:
        result = Evidence(op, "unknown")
    return observe(db, op, result, verifier=verifier)


def observe(
    db: Connection,
    operation: Operation,
    evidence: Evidence,
    *,
    verifier: Connection | None = None,
) -> Record | None:
    """Return no task record when deletion won the race with a final receipt."""
    if evidence.operation != operation:
        raise PermissionError("response mismatch")
    try:
        return _observe_active(db, operation, evidence)
    except PermissionError:
        if verifier is None or not evidence.receipt_ref:
            raise
        original = Verification(
            operation.scope.scope_id, operation.operation_id, operation.binding
        )
        if not clear_deleted(verifier, original, evidence.receipt_ref):
            raise
        return None


def _observe_active(db, operation, evidence):
    with scoped(db, operation.scope):
        return observe_scoped(db, operation, evidence)


def observe_scoped(db, operation, evidence):
    """Seal the observation with the caller's authorized result transaction."""
    if evidence.operation != operation:
        raise PermissionError("response mismatch")
    record = _locked(db, operation)
    if record.observation == "prepared":
        raise PermissionError("not sent")
    if record.receipt_ref:
        if evidence.receipt_ref and (record.observation, record.receipt_ref) != (
            evidence.observation,
            evidence.receipt_ref,
        ):
            raise ValueError("conflicting receipt")
        return record
    if record.observation == evidence.observation or (
        record.observation == "accepted" and evidence.observation == "unknown"
    ):
        return record
    db.execute(
        "UPDATE operation SET observation=%s,receipt_ref=%s WHERE operation_id=%s",
        (evidence.observation, evidence.receipt_ref, operation.operation_id),
    )
    return _locked(db, operation)


def verify(
    db: Connection,
    operation: Operation,
    lookup: Callable[[Operation], Evidence],
    *,
    verifier: Connection | None = None,
) -> Record | None:
    """Only an authorized read adapter, using the original query grant. No fallback to submit."""
    with scoped(db, operation.scope):
        record = _locked(db, operation)
        if (
            record.observation == "prepared"
            or record.receipt_ref
            or record.tracking != "active"
        ):
            return record
        pin = operation.binding
        if not db.execute(
            """SELECT 1 FROM resource_version WHERE scope_id=%s AND resource_id=%s
            AND version=%s AND revoked_at IS NULL FOR SHARE""",
            (operation.scope.scope_id, pin.connection_id, pin.connection_version),
        ).fetchone():
            raise PermissionError("read connection revoked")
    try:
        result = lookup(operation) if pin.query_ref else Evidence(operation, "unknown")
    except OSError:
        result = Evidence(operation, "unknown")
    return observe(db, operation, result, verifier=verifier)


def stop_tracking(db: Connection, operation: Operation) -> Record:
    with scoped(db, operation.scope):
        _locked(db, operation)
        db.execute(
            "UPDATE operation SET tracking='stopped' WHERE operation_id=%s",
            (operation.operation_id,),
        )
        return _locked(db, operation)


def unresolved(db: Connection, operation_id: int) -> Verification | None:
    row = db.execute(
        """SELECT scope_id,connection_id,connection_version,remote_identity_version,credential_version,query_ref
        FROM verification WHERE operation_id=%s""",
        (operation_id,),
    ).fetchone()
    return Verification(row[0], operation_id, Binding(*row[1:])) if row else None


def verify_deleted(
    db: Connection, operation_id: int, lookup: Callable[[Verification], Evidence]
) -> bool:
    """Read the original number with the pinned identity. Never reconstruct a task or request."""
    original = unresolved(db, operation_id)
    if not original or not original.binding.query_ref:
        return False
    try:
        evidence = lookup(original)
    except OSError:
        return False
    if evidence.operation != original:
        raise PermissionError("response mismatch")
    if not evidence.receipt_ref:
        return False
    return clear_deleted(db, original, evidence.receipt_ref)


def clear_deleted(
    db: Connection, verification: Verification, receipt_ref: UUID
) -> bool:
    """After authentication, clear only the original tombstone. Never create an operation."""
    if not isinstance(receipt_ref, UUID) or not receipt_ref.int:
        raise ValueError("not final")
    return db.execute(
        "SELECT clear_verification(%s,%s,%s,%s,%s,%s,%s)",
        (
            verification.scope_id,
            verification.operation_id,
            *astuple(verification.binding),
        ),
    ).fetchone()[0]

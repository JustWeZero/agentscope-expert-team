"""Transaction boundaries for trusted services. No connections are opened on import."""

from contextlib import contextmanager
from dataclasses import astuple, dataclass

import psycopg
from psycopg.pq import TransactionStatus


@dataclass(frozen=True)
class Scope:
    scope_id: int
    org_id: int
    workspace_id: int
    principal_id: int


@dataclass(frozen=True)
class Lease:
    scope_id: int
    task_id: int
    attempt_no: int
    revision_no: int
    stop_epoch: int
    lease_epoch: int
    holder: str


@contextmanager
def scoped(conn: psycopg.Connection, scope: Scope):
    """Bind a verified member for one transaction. Never leak scope via a savepoint."""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("Scope requires a new transaction")
    with conn.transaction():
        conn.execute(
            "SELECT set_config('app.scope_id', %s, true)", (str(scope.scope_id),)
        )
        member = conn.execute(
            """SELECT 1 FROM membership
               WHERE scope_id=%s AND org_id=%s AND workspace_id=%s AND principal_id=%s
               AND enabled FOR SHARE""",
            astuple(scope),
        ).fetchone()
        if not member:
            raise PermissionError("Inactive or mismatched membership")
        yield conn


def lock_lease(conn: psycopg.Connection, token: Lease) -> None:
    """Fence a short write transaction. Call after uploads, never before network I/O."""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError("Lease lock requires an open transaction")
    valid = conn.execute(
        """SELECT 1 FROM lock_execution(%s, %s)
           WHERE attempt_no=%s AND revision_no=%s AND stop_epoch=%s
             AND lease_epoch=%s AND holder=%s""",
        astuple(token),
    ).fetchone()
    if not valid:
        raise PermissionError("Stale lease")

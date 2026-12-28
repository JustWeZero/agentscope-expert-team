"""Resolve variable placeholders only inside the trusted tool adapter."""

import re
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID

from pydantic import SecretStr

from app.credentials import CredentialUnavailable, unseal
from app.sandbox.variables import COLUMNS, NAME, HostGrant, Variable, bind, host_name
from contracts.tools.mcp import ToolRef


class VariableDenied(PermissionError):
    pass


@dataclass(frozen=True)
class Invocation:
    """Identity of the active call and the adapter's configured destination."""

    reply_id: str
    call_id: str
    host: str
    remote: ToolRef | None = None

    def __post_init__(self):
        object.__setattr__(self, "host", host_name(self.host))


def _credential(turn, scope, invocation, source):
    from app.gateway.mcp.transport import registered
    from app.gateway.policy import current_plan, effective
    from app.tools import capabilities, discovery

    policy = effective(turn.db, turn.msg)
    ref = invocation.remote
    if not current_plan(turn):
        raise VariableDenied("variable unavailable")
    if ref is None:
        if policy.delegated:
            raise VariableDenied("variable unavailable")
        return None
    expert = int(turn.msg.resource_id), turn.msg.version
    refs, _ = capabilities.expert_refs(turn.db, scope, *expert)
    if ref not in refs or not policy.permits(ref.name):
        raise VariableDenied("variable unavailable")
    try:
        binding = capabilities.definition(turn.db, scope, ref)
    except capabilities.CapabilityDenied:
        raise VariableDenied("variable unavailable") from None
    if not binding.credential_variable or registered(binding.endpoint).host != invocation.host:
        raise VariableDenied("variable unavailable")
    selected = binding
    if binding.tool.load == "lazy":
        if not discovery.inspected(turn, ref):
            raise VariableDenied("variable unavailable")
        selected = discovery.bound(turn.db, scope, *expert)
    if selected is None or source != (selected.id, selected.version):
        raise VariableDenied("variable unavailable")
    return binding.credential_variable


@contextmanager
def _active(turn, invocation: Invocation):
    with turn.authorized() as scope:
        pending = turn.db.execute(
            """
            SELECT source_id,source_version FROM tool_call
            WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s) AND call_path='root'
              AND reply_id=%s AND call_id=%s AND writer_epoch=%s
              AND started_at IS NOT NULL AND finished_at IS NULL AND wait_version IS NULL
            """,
            (*turn.key, invocation.reply_id, invocation.call_id, turn.epoch),
        ).fetchone()
        if not pending:
            raise VariableDenied("variable unavailable")
        credential = _credential(turn, scope, invocation, pending)
        bind(turn.db, scope)
        yield scope, credential


def _selected(db, scope, name: str) -> Variable:
    row = db.execute(
        f"""
        SELECT {COLUMNS} FROM runtime_variable
        WHERE org_id=%s AND name=%s AND (
            owner_id IS NULL OR (owner_id=%s AND workspace_id=%s)
        )
        ORDER BY owner_id NULLS LAST LIMIT 1 FOR SHARE
        """,
        (scope.org_id, name, scope.principal_id, scope.workspace_id),
    ).fetchone()
    if not row:
        raise VariableDenied("variable unavailable")
    return Variable(*row)


def _granted(db, variable: Variable, grant: HostGrant) -> bytes:
    row = db.execute(
        """
        SELECT ciphertext FROM runtime_variable_grant
        WHERE variable_id=%s AND workspace_id=%s AND host=%s
        """,
        (variable.id, grant.workspace_id, grant.host),
    ).fetchone()
    if not row:
        raise VariableDenied("variable unavailable")
    return row[0]


def for_mcp(db, scope, name: str, host: str, *, importing=False) -> tuple[str, int, int]:
    """Import checks run under the identity role. Execution requires a published package."""
    if not re.fullmatch(NAME, name):
        raise VariableDenied("variable unavailable")
    grant = HostGrant(scope.workspace_id, host_name(host))
    query = (
        "SELECT * FROM mcp_import_variable(%s,%s,%s)" if importing
        else "SELECT * FROM mcp_package_variable(%s,%s,%s)"
    )
    row = db.execute(query, (scope.scope_id, name, grant.host)).fetchone()
    if not row:
        raise VariableDenied("variable unavailable")
    variable = Variable(*row[:-1])
    try:
        token = unseal(row[-1], variable.binding(grant))
    except CredentialUnavailable:
        raise VariableDenied("variable unavailable") from None
    return token, variable.id, variable.version


def placeholder(turn, invocation: Invocation, name: str) -> str:
    """Pin one variable revision per name and call, including on retries."""
    if not re.fullmatch(NAME, name):
        raise VariableDenied("variable unavailable")
    with _active(turn, invocation) as (scope, credential):
        if credential is not None and credential != name:
            raise VariableDenied("variable unavailable")
        variable = _selected(turn.db, scope, name)
        _granted(turn.db, variable, HostGrant(scope.workspace_id, invocation.host))
        key = (*turn.key[:2], invocation.call_id, turn.epoch, name)
        turn.db.execute(
            """INSERT INTO runtime_variable_reference
               (scope_id,task_id,call_id,lease_epoch,name,host,variable_id,version)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (scope_id,task_id,call_id,lease_epoch,name) DO NOTHING""",
            (*key, invocation.host, variable.id, variable.version),
        )
        opaque, host, var_id, version = turn.db.execute(
            """SELECT placeholder,host,variable_id,version FROM runtime_variable_reference
               WHERE (scope_id,task_id,call_id,lease_epoch,name)=(%s,%s,%s,%s,%s)""",
            key,
        ).fetchone()
        if (host, var_id, version) != (invocation.host, variable.id, variable.version):
            raise VariableDenied("variable unavailable")
        return f"aet-var:{opaque}"


def redeem(turn, invocation: Invocation, reference: str) -> SecretStr:
    """Recheck the lease, call, local shadow, current revision and host at use time."""
    if not re.fullmatch(r"aet-var:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", reference):
        raise VariableDenied("variable unavailable")
    token = UUID(reference.removeprefix("aet-var:"))
    with _active(turn, invocation) as (scope, credential):
        row = turn.db.execute(
            """SELECT name,variable_id,version FROM runtime_variable_reference
               WHERE (scope_id,task_id,call_id,lease_epoch,host,placeholder)=(%s,%s,%s,%s,%s,%s)""",
            (*turn.key[:2], invocation.call_id, turn.epoch, invocation.host, token),
        ).fetchone()
        if not row:
            raise VariableDenied("variable unavailable")
        name, var_id, version = row
        if credential is not None and credential != name:
            raise VariableDenied("variable unavailable")
        variable = _selected(turn.db, scope, name)
        if (variable.id, variable.version) != (var_id, version):
            raise VariableDenied("variable unavailable")
        grant = HostGrant(scope.workspace_id, invocation.host)
        try:
            value = unseal(_granted(turn.db, variable, grant), variable.binding(grant))
        except CredentialUnavailable:
            raise VariableDenied("variable unavailable") from None
        turn.db.execute(
            "UPDATE runtime_variable_reference SET redemptions=redemptions+1 WHERE placeholder=%s",
            (token,),
        )
        return SecretStr(value)

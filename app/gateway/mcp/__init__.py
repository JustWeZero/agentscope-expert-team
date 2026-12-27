"""One remote read-only dispatch for a committed and still-authorized tool call."""

import json
import math

from psycopg.types.json import Jsonb

from app.gateway import variables
from app.gateway.policy import current_plan, effective
from app.tools import digest
from app.tools.capabilities import CapabilityDenied, definition, expert_refs
from app.tools.results import clean
from contracts.tools.mcp import ToolRef

from .transport import MCPUnavailable, registered, session, tools


def _active(turn, scope, ref, reply_id, call, control=None):
    if not current_plan(turn):
        raise CapabilityDenied("trial approval expired")
    refs, _ = expert_refs(turn.db, scope, int(turn.msg.resource_id), turn.msg.version)
    if ref not in refs or not effective(turn.db, turn.msg).permits(ref.name):
        raise CapabilityDenied("tool is not bound to this expert")
    binding = definition(turn.db, scope, ref)
    selected_source = binding
    if control is not None:
        from app.tools import discovery

        if (
            discovery.bound(turn.db, scope, int(turn.msg.resource_id), turn.msg.version) != control
            or binding.tool.load != "lazy"
            or not discovery.inspected(turn, ref)
        ):
            raise CapabilityDenied("lazy tool was not inspected")
        selected_source = control
    request = digest(selected_source.source, call)
    row = turn.db.execute(
        """SELECT 1 FROM tool_call WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s)
           AND call_path='root' AND reply_id=%s AND call_id=%s AND writer_epoch=%s
           AND started_at IS NOT NULL AND finished_at IS NULL AND wait_version IS NULL
           AND (source_id,source_version,input_hash)=(%s,%s,%s)""",
        (*turn.key, reply_id, call["id"], turn.epoch,
         selected_source.id, selected_source.version, request),
    ).fetchone()
    if not row:
        raise CapabilityDenied("tool has no matching committed call")
    return binding, request


def prior_dispatch(db, key, fingerprint):
    row = db.execute(
        """SELECT fingerprint,result FROM capability_dispatch
           WHERE (scope_id,task_id,call_id)=(%s,%s,%s)""",
        key,
    ).fetchone()
    if row is None:
        return None
    if row[0] != fingerprint:
        raise CapabilityDenied("tool dispatch conflicts with the committed input")
    return row[1] if row[1] is not None else {"error": "transport_unknown"}


def sealed_dispatch(turn, call_id: str, fingerprint: bytes) -> bool:
    row = turn.db.execute(
        """SELECT fingerprint,result FROM capability_dispatch
           WHERE (scope_id,task_id,call_id)=(%s,%s,%s)""",
        (*turn.key[:2], call_id),
    ).fetchone()
    return row is not None and row[0] == fingerprint and row[1] is not None


def _project(result, fields: tuple[str, ...], credential: str | None) -> dict:
    if result.is_error:
        return {"error": "tool_error"}
    structured = result.structured_content
    if not isinstance(structured, dict):
        return {"error": "missing_structured_result"}
    selected = {}
    for name in fields:
        value = structured.get(name)
        if isinstance(value, str):
            if credential and credential in value:
                continue
            selected[name] = value
        elif type(value) in (bool, int, float) and not (
            isinstance(value, float) and not math.isfinite(value)
        ):
            selected[name] = value
    return {"value": clean(selected)}


async def invoke(turn, ref: ToolRef, reply_id: str, call: dict, *, control=None) -> dict:
    """Use the exact verified assistant frame, then replay only a sealed receipt."""
    try:
        function = call["function"]
        args = json.loads(function["arguments"])
        expected = ref.name if control is None else control.tool.name
        if call["type"] != "function" or function["name"] != expected or not isinstance(args, dict):
            raise ValueError
        if control is not None:
            if args.get("action") != "call" or args.get("kind") != "tool" or args.get("name") != ref.name:
                raise ValueError
            args = args["arguments"]
            if not isinstance(args, dict):
                raise ValueError
        key = (*turn.key[:2], call["id"])
    except (KeyError, TypeError, ValueError, RecursionError):
        raise CapabilityDenied("invalid tool frame") from None

    with turn.authorized() as scope:
        binding, fingerprint = _active(turn, scope, ref, reply_id, call, control)
        previous = prior_dispatch(turn.db, key, fingerprint)
    if previous is not None:
        return previous
    if not binding.tool.spec.accepts(args):
        return {"error": "invalid_arguments", "hint": "Use the declared tool inputs."}

    target = registered(binding.endpoint)
    invocation = variables.Invocation(reply_id, call["id"], target.host, ref)
    reference = None
    credential = None
    if binding.credential_variable:
        reference = variables.placeholder(turn, invocation, binding.credential_variable)
        credential = variables.redeem(turn, invocation, reference).get_secret_value()
    dispatched = False
    try:
        async with session(binding.endpoint, credential) as peer:
            live = (await tools(peer)).get(ref.name)
            if live is None or live.fingerprint() != ref.fingerprint:
                with turn.authorized() as scope:
                    _active(turn, scope, ref, reply_id, call, control)
                    turn.db.execute(
                        """UPDATE capability_release SET drifted=true
                           WHERE (scope_id,package_id,version)=(%s,%s,%s) AND NOT drifted""",
                        (scope.scope_id, int(ref.package_id), ref.version),
                    )
                return {"error": "source_changed"}
            if reference is not None:
                latest = variables.redeem(turn, invocation, reference).get_secret_value()
                if latest != credential:
                    raise CapabilityDenied("MCP credential changed")
            with turn.authorized() as scope:
                _active(turn, scope, ref, reply_id, call, control)
                previous = prior_dispatch(turn.db, key, fingerprint)
                if previous is not None:
                    return previous
                turn.db.execute(
                    """INSERT INTO capability_dispatch(
                           scope_id,task_id,call_id,fingerprint,target_id,target_version)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (*key, fingerprint, binding.id, binding.version),
                )
            dispatched = True
            result = _project(await peer.call_tool(ref.name, args), binding.tool.fields, credential)
    except MCPUnavailable:
        if not dispatched:
            return {"error": "mcp_unavailable"}
        result = {"error": "transport_unknown"}
    with turn.authorized() as scope:
        _active(turn, scope, ref, reply_id, call, control)
        turn.db.execute(
            """UPDATE capability_dispatch SET result=%s
               WHERE (scope_id,task_id,call_id)=(%s,%s,%s) AND result IS NULL""",
            (Jsonb(result), *key),
        )
    return result

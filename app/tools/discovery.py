"""Read-only discovery and scoped execution for lazily bound capabilities."""

import json
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from app.tools import capabilities
from contracts.tools.mcp import ToolSpec

NAME = "discover_capability"
_SPEC = ToolSpec(
    name=NAME,
    description="List available capability summaries, inspect a listed capability, then call an inspected tool.",
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "inspect", "call"]},
            "kind": {"type": "string", "enum": ["tool", "skill"]},
            "name": {"type": "string", "maxLength": 64},
            "arguments": {"type": "object", "additionalProperties": True},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
)


@dataclass(frozen=True)
class Binding:
    id: int
    version: int
    tool: ToolSpec = _SPEC

    @property
    def source(self) -> str:
        return f"capability-control:{self.id}:{self.version}:{self.tool.fingerprint()}"


def bound(db, scope, expert_id, expert_version) -> Binding | None:
    if not db.execute(
        "SELECT to_regclass('public.capability_expert_control')"
    ).fetchone()[0]:
        return None
    row = db.execute(
        """SELECT source_id,source_version FROM capability_expert_control
           WHERE (scope_id,expert_id,expert_version)=(%s,%s,%s)""",
        (scope.scope_id, expert_id, expert_version),
    ).fetchone()
    return Binding(*row) if row else None


def needs_discovery(db, scope, refs, skills) -> bool:
    entries = capabilities.catalog(db, scope, refs, skills)
    return any(item["load"] == "lazy" for item in entries["tools"] + entries["skills"])


def _verified(turn, scope, binding, reply_id, call):
    from app.gateway.policy import current_plan, effective
    from app.tools import digest

    if (
        not current_plan(turn)
        or bound(turn.db, scope, int(turn.msg.resource_id), turn.msg.version) != binding
        or call["function"]["name"] != NAME
    ):
        raise capabilities.CapabilityDenied("discovery tool unavailable")
    signature = digest(binding.source, call)
    row = turn.db.execute(
        """SELECT 1 FROM tool_call WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s)
           AND reply_id=%s AND call_id=%s AND writer_epoch=%s AND call_path='root'
           AND started_at IS NOT NULL AND finished_at IS NULL AND wait_version IS NULL
           AND (source_id,source_version,input_hash)=(%s,%s,%s)""",
        (
            *turn.key,
            reply_id,
            call["id"],
            turn.epoch,
            binding.id,
            binding.version,
            signature,
        ),
    ).fetchone()
    if not row:
        raise capabilities.CapabilityDenied("discovery call unavailable")
    refs = capabilities.expert_refs(
        turn.db, scope, int(turn.msg.resource_id), turn.msg.version
    )
    return effective(turn.db, turn.msg).discovery(*refs), signature


def _earlier(turn, action, kind=None, name=None, fingerprint=None) -> bool:
    return bool(
        turn.db.execute(
            """SELECT 1 FROM capability_dispatch d JOIN tool_call c USING(scope_id,task_id,call_id)
           WHERE (c.scope_id,c.task_id,c.attempt_no)=(%s,%s,%s)
             AND c.call_path='root' AND c.finished_at IS NOT NULL
             AND d.result->>'operation'=%s AND (%s::text IS NULL OR d.result->>'kind'=%s)
             AND (%s::text IS NULL OR d.result->>'name'=%s)
             AND (%s::text IS NULL OR d.result->>'fingerprint'=%s)
           LIMIT 1""",
            (*turn.key, action, kind, kind, name, name, fingerprint, fingerprint),
        ).fetchone()
    )


def inspected(turn, ref) -> bool:
    return _earlier(turn, "inspect", "tool", ref.name, ref.fingerprint)


def _inventory(db, scope, refs, skills) -> dict:
    current = capabilities.catalog(db, scope, refs, skills)
    return {
        kind: [
            {"name": item["ref"]["name"], "description": item["description"]}
            for item in current[kind]
            if item["load"] == "lazy"
        ]
        for kind in ("tools", "skills")
    }


async def invoke(turn, binding: Binding, reply_id: str, call: dict) -> dict:
    from app.gateway import mcp

    raw = call["function"]["arguments"]
    try:
        options = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {"error": "invalid_arguments"}
    if not isinstance(options, dict) or not binding.tool.accepts(options):
        return {"error": "invalid_arguments"}
    action = options["action"]
    fields = {
        "list": {"action"},
        "inspect": {"action", "kind", "name"},
        "call": {"action", "kind", "name", "arguments"},
    }
    if set(options) != fields[action] or (
        action == "call" and options["kind"] != "tool"
    ):
        return {"error": "invalid_arguments"}

    with turn.authorized() as scope:
        (refs, skills), signature = _verified(turn, scope, binding, reply_id, call)
        target = None
        if action == "list":
            result = {"operation": "list", **_inventory(turn.db, scope, refs, skills)}
        else:
            kind, name = options["kind"], options["name"]
            if not _earlier(turn, "list"):
                return {"error": "discover_first"}
            pinned = refs if kind == "tool" else skills
            ref = next((ref for ref in pinned if ref.name == name), None)
            if ref is None:
                return {"error": "capability_unavailable"}
            if kind == "tool":
                item = capabilities.definition(turn.db, scope, ref).tool
                definition = item.spec.declaration()
            else:
                item = capabilities.skill(turn.db, scope, ref)
                definition = item.text
            if item.load != "lazy":
                return {"error": "capability_unavailable"}
            if action == "call":
                if not inspected(turn, ref):
                    return {"error": "inspect_first"}
                target = ref
            result = {
                "operation": "inspect",
                "kind": kind,
                "name": name,
                "fingerprint": ref.fingerprint,
                "definition": definition,
            }
        if target is None:
            key = (*turn.key[:2], call["id"])
            cached = mcp.prior_dispatch(turn.db, key, signature)
            if cached is not None:
                if cached != result:
                    raise capabilities.CapabilityDenied(
                        "discovery result no longer matches"
                    )
                return cached
            turn.db.execute(
                """INSERT INTO capability_dispatch(scope_id,task_id,call_id,fingerprint,result)
                   VALUES (%s,%s,%s,%s,%s)""",
                (*key, signature, Jsonb(result)),
            )
            return result
    result = await mcp.invoke(turn, target, reply_id, call, control=binding)
    if result.get("error") == "source_changed":
        raise capabilities.CapabilityDenied("inspected tool definition changed")
    return {"operation": "call", **result}

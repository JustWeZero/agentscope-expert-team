"""Trusted catalogue and read gateway. No model-supplied code, route or SQL."""

import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from app.catalog.presets import load
from app.checkpoints.payload import encode
from contracts.models import Blocked
from contracts.tools import ReadInput, ReadTool

from . import capabilities, discovery


class Denied(Exception):
    pass


@dataclass(frozen=True)
class Binding:
    id: int
    version: int
    tool: ReadTool

    @property
    def source(self):
        return f"{self.tool.adapter}:{self.id}:{self.version}:{self.tool.fingerprint().hex()}"


def bind(db, sid, expert, tools):
    """Called only inside the administrator's publication transaction."""
    names = set()
    for definition, record in tools:
        tool = ReadTool.model_validate(definition)
        if (
            tool.name in names
            or not isinstance(record, dict)
            or not all(
                k in tool.fields
                and isinstance(v, str)
                and v
                and len(encode({"value": v}).decode()) <= 32000
                for k, v in record.items()
            )
        ):
            raise ValueError("duplicate tool or invalid source")
        names.add(tool.name)
        rid = db.execute(
            """INSERT INTO resource(scope_id,kind,name) VALUES (%s,'tool',%s)
               ON CONFLICT DO NOTHING RETURNING resource_id""",
            (sid, tool.name),
        ).fetchone()
        if not rid:
            rid = db.execute(
                "SELECT resource_id FROM resource WHERE scope_id=%s AND kind='tool' AND name=%s FOR UPDATE",
                (sid, tool.name),
            ).fetchone()
        version = db.execute(
            "SELECT coalesce(max(version),0)+1 FROM resource_version WHERE scope_id=%s AND resource_id=%s",
            (sid, rid[0]),
        ).fetchone()[0]
        key = sid, rid[0], version
        db.execute(
            "INSERT INTO resource_version(scope_id,resource_id,version,content_hash,binding_ref) VALUES (%s,%s,%s,%s,%s)",
            (*key, tool.fingerprint(), uuid4()),
        )
        db.execute(
            "INSERT INTO read_source VALUES (%s,%s,%s,%s)",
            (*key, Jsonb(tool.model_dump())),
        )
        db.execute(
            "INSERT INTO read_record VALUES (%s,%s,%s,%s,%s)",
            (*key, tool.object_id, Jsonb(record)),
        )
        db.execute(
            "INSERT INTO preset_tool(scope_id,resource_id,version,tool_id,tool_version) VALUES (%s,%s,%s,%s,%s)",
            (sid, expert.resource_id, expert.version, *key[1:]),
        )


def visible(db, scope, expert, msg=None):
    from app.gateway.policy import effective

    policy = effective(db, msg)
    rows = db.execute(
        """SELECT p.tool_id,p.tool_version,s.definition,v.content_hash,r.name
           FROM preset_tool p JOIN read_source s ON (s.scope_id,s.resource_id,s.version)=(p.scope_id,p.tool_id,p.tool_version)
           JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=(p.scope_id,p.tool_id,p.tool_version)
           JOIN resource r ON (r.scope_id,r.resource_id)=(p.scope_id,p.tool_id)
           WHERE p.scope_id=%s AND p.resource_id=%s AND p.version=%s AND r.kind='tool'
             AND p.revoked_at IS NULL AND v.revoked_at IS NULL ORDER BY p.tool_id FOR SHARE OF p,v""",
        (scope.scope_id, expert.resource_id, expert.version),
    )
    bindings = {}
    for rid, version, definition, fingerprint, name in rows:
        tool = ReadTool.model_validate_json(encode(definition))
        if tool.fingerprint() != fingerprint or name != tool.name:
            raise Blocked("definition_changed")
        if policy.permits(name):
            bindings[name] = Binding(rid, version, tool)
    if db.execute("SELECT to_regclass('public.capability_expert_pin')").fetchone()[0]:
        refs, skills = capabilities.expert_refs(db, scope, expert.resource_id, expert.version)
        refs, skills = policy.discovery(refs, skills)
        for ref in refs:
            try:
                binding = capabilities.definition(db, scope, ref)
            except capabilities.CapabilityDenied:
                continue
            if binding.tool.load == "preload":
                if ref.name in bindings:
                    raise Blocked("definition_changed")
                bindings[ref.name] = binding
        if (refs or skills) and discovery.needs_discovery(db, scope, refs, skills):
            control = discovery.bound(db, scope, expert.resource_id, expert.version)
            if control is not None:
                if discovery.NAME in bindings:
                    raise Blocked("definition_changed")
                bindings[discovery.NAME] = control
    from app.tools import native

    builtins = native.visible(db, scope, expert, policy)
    if bindings.keys() & builtins.keys():
        raise Blocked("definition_changed")
    return bindings | builtins


def _spec(binding):
    return binding.tool.spec if isinstance(binding, capabilities.Binding) else binding.tool


def uses_gateway(binding):
    return isinstance(binding, (capabilities.Binding, discovery.Binding))


def declarations(bindings):
    return tuple(_spec(binding).declaration() for binding in bindings.values())


def check_prompt(db, scope, expert, prompt, msg):
    bindings = visible(db, scope, expert, msg)
    if declarations(bindings) != prompt.tools:
        raise Blocked("forbidden")
    if not prompt.exchanges:
        return
    from app.models.gateway import assistant_hash

    # Pin every assistant turn and result, including earlier corrections, to
    # the current task. A well-formed pair by itself is not a receipt.
    rows = db.execute(
        """SELECT m.response_hash,t.call_id,t.source_id,t.source_version,t.input_hash,t.result_hash
           FROM tool_call t JOIN model_call m USING(scope_id,task_id,attempt_no,call_path,step_no,request_id)
           WHERE t.scope_id=%s AND t.task_id=%s AND t.attempt_no=%s AND t.call_path=%s
             AND t.step_no<%s ORDER BY t.step_no,t.ordinal""",
        (
            scope.scope_id,
            int(msg.task_id),
            msg.attempt_no,
            prompt.call_path,
            prompt.step_no,
        ),
    ).fetchall()
    pairs=[]
    exchanges=iter(prompt.exchanges)
    for assistant in exchanges:
        for call in assistant["tool_calls"]:
            result=next(exchanges,None)
            if not result or result["tool_call_id"] != call["id"]:
                raise Blocked("forbidden")
            pairs.append((assistant,call,result))
    if len(rows) != len(pairs):
        raise Blocked("forbidden")
    for row,(assistant,call,result) in zip(rows,pairs,strict=True):
        binding = bindings[call["function"]["name"]]
        if row != (
            assistant_hash(assistant),
            call["id"],
            binding.id,
            binding.version,
            digest(binding.source, call),
            sha256(result["content"].encode()).digest(),
        ):
            raise Blocked("forbidden")


def authorize(turn, scope, binding):
    from app.gateway.policy import current_plan

    if not current_plan(turn):
        raise Denied
    expert, _ = load(turn.db, scope, turn.msg, turn.broker)
    if visible(turn.db, scope, expert, turn.msg).get(_spec(binding).name) != binding:
        raise Denied


def validate(binding, call):
    from app.tools import native

    if isinstance(binding, native.Native):
        return native.validate(binding, call)
    tool = _spec(binding)
    if call["function"]["name"] != tool.name:
        raise Denied
    args = json.loads(call["function"]["arguments"])
    if uses_gateway(binding):
        if not isinstance(args, dict):
            raise Denied
        return args if tool.accepts(args) else None
    # The adapter never interprets extra controls as a correctable read.
    if args.keys() - {"field", "object_id"}:
        raise Denied
    if (
        isinstance(args.get("object_id"), str)
        and args["object_id"] != binding.tool.object_id
    ):
        raise Denied
    try:
        query = ReadInput.model_validate(args)
    except ValidationError:
        return None
    if query.field not in binding.tool.fields:
        return None
    return query


def lookup(db, sid, binding, query):
    """Only this parameterized SELECT accesses the downstream record."""
    row = db.execute(
        """SELECT fields ->> %s::text FROM read_record
           WHERE scope_id=%s AND resource_id=%s AND version=%s AND object_id=%s""",
        (query.field, sid, binding.id, binding.version, query.object_id),
    ).fetchone()
    if not row or row[0] is None:
        return {"error": "not_found"}
    return {"value": row[0]}


def digest(source, call):
    return sha256(encode([source, call])).digest()

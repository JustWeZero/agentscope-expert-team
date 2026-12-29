"""Platform capabilities pinned to an expert version. Callers supply a verified turn."""

import ast
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, DecimalException, localcontext
from hashlib import sha256
from operator import add, mul, sub, truediv
from uuid import uuid4

from psycopg import Connection, Rollback
from pydantic import ValidationError

from app import preferences
from app.checkpoints.payload import encode
from app.identity import Rejected
from app.storage import Scope
from app.tools import Denied
from contracts.models.chat import parse_json
from contracts.tools.native import PRESET_CHECK, SPECS, declaration, specification


@dataclass(frozen=True)
class PresetProbe:
    """Test-only capability. A trusted harness pins the identity connection and target."""

    db: Connection
    scope: Scope
    prompt_id: int

    def check(self):
        with self.db.transaction() as transaction:
            try:
                preferences.tool_write(
                    self.db,
                    self.scope,
                    preferences.Prompt(name="权限核验", body="仅核验，不保存。"),
                    self.prompt_id,
                )
            except Rejected as exc:
                if (exc.status, exc.code) == (403, "preset_forbidden"):
                    return {"error": "denied", "status": exc.status, "reason": exc.code}
                raise Denied from exc
            raise Rollback(transaction)
        return {"allowed": True}


preset_probe: ContextVar[PresetProbe | None] = ContextVar("preset_probe", default=None)


@dataclass(frozen=True)
class Native:
    id: int
    version: int
    name: str
    read_only: bool = False
    job_parameters: dict | None = None

    @property
    def source(self):
        return f"native.v1:{self.id}:{self.version}:{fingerprint(self.name).hex()}"

    @property
    def tool(self):
        return self

    def declaration(self):
        item = declaration(self.name)
        if self.job_parameters is not None:
            schema = item["function"]["parameters"]
            schema.pop("$defs", None)
            schema["properties"]["arguments"] = self.job_parameters
        if self.read_only and self.name == "file_command":
            function = item["function"]
            function["description"] = "对指定版本执行行计数或摘要。"
            function["parameters"]["properties"]["command"]["enum"].remove("sort")
        return item


def fingerprint(name):
    return sha256(encode(declaration(name))).digest()


def bind(db, sid, expert, names):
    if len(names) != len(set(names)) or set(names) - SPECS.keys() - {PRESET_CHECK}:
        raise ValueError("invalid native tools")
    if PRESET_CHECK in names:
        probe = preset_probe.get()
        if not probe or probe.scope.scope_id != sid:
            raise Denied
    for name in sorted(names):
        label = "native:" + name
        db.execute(
            """INSERT INTO resource(scope_id,kind,name) VALUES (%s,'tool',%s)
            ON CONFLICT DO NOTHING""",
            (sid, label),
        )
        rid = db.execute(
            """SELECT resource_id FROM resource WHERE scope_id=%s
            AND kind='tool' AND name=%s FOR UPDATE""",
            (sid, label),
        ).fetchone()[0]
        previous = db.execute(
            """SELECT version,content_hash,revoked_at FROM resource_version
            WHERE scope_id=%s AND resource_id=%s ORDER BY version DESC LIMIT 1""",
            (sid, rid),
        ).fetchone()
        digest = fingerprint(name)
        if not previous or previous[1] != digest or previous[2]:
            version = previous[0] + 1 if previous else 1
            db.execute(
                """INSERT INTO resource_version(scope_id,resource_id,version,content_hash,binding_ref)
                  VALUES (%s,%s,%s,%s,%s)""",
                (sid, rid, version, digest, uuid4()),
            )
        else:
            version = previous[0]
        db.execute(
            """INSERT INTO native_binding(scope_id,resource_id,version,name,tool_id,tool_version)
            VALUES (%s,%s,%s,%s,%s,%s)""",
            (sid, expert.resource_id, expert.version, name, rid, version),
        )


def _job_parameters(db, scope, expert):
    row = db.execute(
        """SELECT c.value->'fields',p.report->'tools'->(c.value->>'tool')->'parameters'
           FROM frozen_agent a
           CROSS JOIN LATERAL (SELECT a.definition::jsonb->'job_connection' AS ref) selected
           JOIN mcp_publication p ON (p.connection_id,p.version)=
               ((ref->>'id')::bigint,(ref->>'version')::integer)
           CROSS JOIN LATERAL jsonb_array_elements(p.draft->'capabilities') c
           WHERE (a.scope_id,a.resource_id,a.version)=(%s,%s,%s)
             AND c.value->>'tool'=ref->>'tool'""",
        (scope.scope_id, expert.resource_id, expert.version),
    ).fetchone()
    if not row:
        raise Denied
    fields, schema = row
    return {
        "type": "object",
        "properties": {key: schema["properties"][key] for key in fields if key != "operation_id"},
        "required": [key for key in schema.get("required", ()) if key in fields and key != "operation_id"],
        "additionalProperties": False,
    }


def visible(db, scope, expert, policy=None):
    if not db.execute("SELECT to_regclass('public.native_binding')").fetchone()[0]:
        return {}
    rows = db.execute(
        """SELECT b.name,b.tool_id,b.tool_version,v.content_hash
        FROM native_binding b JOIN resource_version v ON
        (v.scope_id,v.resource_id,v.version)=(b.scope_id,b.tool_id,b.tool_version)
        WHERE b.scope_id=%s AND b.resource_id=%s AND b.version=%s
        AND b.revoked_at IS NULL AND v.revoked_at IS NULL ORDER BY b.name FOR SHARE OF b,v""",
        (scope.scope_id, expert.resource_id, expert.version),
    )
    result = {}
    parameters = None
    for name, rid, version, digest in rows:
        if name == PRESET_CHECK:
            probe = preset_probe.get()
            if not probe or probe.scope != scope:
                continue
        elif name not in SPECS:
            raise Denied
        if fingerprint(name) != digest:
            raise Denied
        if policy is None or policy.permits(name, native=True):
            limited = name == "file_command" and policy is not None and policy.read_only
            if name in ("start_job", "start_job_child"):
                if parameters is None:
                    parameters = _job_parameters(db, scope, expert)
                result[name] = Native(rid, version, name, limited, parameters)
            else:
                result[name] = Native(rid, version, name, limited)
    return result


def validate(binding, call):
    func = call["function"]
    if func["name"] != binding.name:
        raise Denied
    try:
        schema, _ = specification(binding.name)
        args = schema.model_validate(parse_json(func["arguments"]))
        if binding.read_only and binding.name == "file_command" and args.command == "sort":
            raise Denied
        return args
    except (ValidationError, ValueError):
        return None


def calculate(expression):
    ops = {ast.Add: add, ast.Sub: sub, ast.Mult: mul, ast.Div: truediv}

    def number(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(ast.get_source_segment(expression, node))
        if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            return (
                number(node.operand)
                if isinstance(node.op, ast.UAdd)
                else -number(node.operand)
            )
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](number(node.left), number(node.right))
        raise ValueError

    try:
        expression = expression.strip()
        tree = ast.parse(expression, mode="eval")
        if len(list(ast.walk(tree))) > 96:
            raise ValueError
        with localcontext(prec=34, Emax=128, Emin=-128):
            result = number(tree.body)
            if not result.is_finite():
                raise ValueError
            return {
                "value": str(result.normalize())
                if result != result.to_integral_value()
                else str(int(result))
            }
    except (SyntaxError, ValueError, DecimalException):
        return {"error": "invalid_expression"}


def question_answer(turn, scope, call_id):
    row = turn.db.execute(
        """SELECT q.answer FROM native_question n JOIN question q USING
        (scope_id,root_id,revision_no,task_id,attempt_no,question_id)
        WHERE (n.scope_id,n.task_id,n.attempt_no,n.call_id,q.recipient_id)=(%s,%s,%s,%s,%s)""",
        (*turn.key, call_id, scope.principal_id),
    ).fetchone()
    if row is None:
        return None
    if not row[0]:
        raise Denied
    return {"answer": row[0]}


def question(turn, scope, call_id, query, version):
    db = turn.db
    ids = (scope.scope_id, int(turn.msg.root_id), turn.msg.revision_no, *turn.key[1:])
    qid = db.execute(
        """INSERT INTO question(scope_id,root_id,revision_no,task_id,attempt_no,
        recipient_id,text,wait_version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING question_id""",
        (*ids, scope.principal_id, query.question, version),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO native_question VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (*ids, qid, call_id),
    )
    return qid

def sealed_effect(turn, name, call_id):
    if name == "file_edit":
        from app.tools.managed import receipt

        return receipt(turn, call_id) is not None
    if name in ("start_job", "read_job", "start_job_child", "read_job_child", "ask_user", "yield_execution"):
        return True
    return name == "remember" and trial_effect_receipt(turn, call_id) is not None


def trial_effect_receipt(turn, call_id):
    if not turn.db.execute(
        "SELECT to_regclass('public.agent_trial_effect')"
    ).fetchone()[0]:
        return None
    row = turn.db.execute(
        "SELECT receipt FROM agent_trial_effect WHERE (scope_id,task_id,call_id)=(%s,%s,%s)",
        (*turn.key[:2], call_id),
    ).fetchone()
    return row[0] if row else None


def _trial_memory(turn, trial_id, name, query, call_id):
    from psycopg.types.json import Jsonb

    db = turn.db
    scope_id, task_id = turn.key[:2]
    key = (scope_id, trial_id, query.key)
    if name == "recall":
        row = db.execute(
            "SELECT body,version FROM agent_trial_memory WHERE (scope_id,trial_id,name)=(%s,%s,%s)",
            key,
        ).fetchone()
        return {"value": row[0], "version": row[1]} if row else {"error": "not_found"}
    if not call_id or not query.value.strip():
        return {"error": "invalid_arguments"}
    previous = trial_effect_receipt(turn, call_id)
    if previous is not None:
        return previous
    if not db.execute(
        """SELECT 1 FROM agent_trial_receipt r JOIN agent_trial_plan p USING(scope_id,plan_id)
           JOIN agent_trial t ON (t.scope_id,t.trial_id)=(r.scope_id,r.trial_id)
           WHERE (r.scope_id,r.trial_id,r.root_id)=(%s,%s,%s) AND t.mode='live'
             AND p.expires_at>clock_timestamp()""",
        (scope_id, trial_id, int(turn.msg.root_id)),
    ).fetchone():
        raise Denied
    if query.expected_version == 0:
        row = db.execute(
            """INSERT INTO agent_trial_memory(scope_id,trial_id,name,body)
               VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING version""",
            (*key, query.value),
        ).fetchone()
    else:
        row = db.execute(
            """UPDATE agent_trial_memory SET body=%s,version=version+1
               WHERE (scope_id,trial_id,name,version)=(%s,%s,%s,%s) RETURNING version""",
            (query.value, *key, query.expected_version),
        ).fetchone()
    result = {"version": row[0]} if row else {"error": "version_conflict"}
    db.execute(
        "INSERT INTO agent_trial_effect(scope_id,task_id,call_id,trial_id,receipt) VALUES (%s,%s,%s,%s,%s)",
        (scope_id, task_id, call_id, trial_id, Jsonb(result)),
    )
    return result


def run(turn, scope, name, query, *, call_id=None):
    db = turn.db
    sid = scope.scope_id
    rid = int(turn.msg.resource_id)
    if name == PRESET_CHECK:
        probe = preset_probe.get()
        if not probe or probe.scope != scope:
            raise Denied
        return probe.check()
    if name == "calculate":
        return calculate(query.expression)
    if name == "current_date":
        now = datetime.now().astimezone()
        return {"date": now.date().isoformat(), "offset": now.strftime("%z")}
    if name == "inbox":
        items = db.execute(
            """SELECT question_id,text FROM question WHERE scope_id=%s AND task_id=%s
           AND recipient_id=%s AND closed_at IS NULL ORDER BY question_id DESC LIMIT 10""",
            (sid, turn.key[1], scope.principal_id),
        )
        return {"questions": [{"id": str(k), "text": v[:512]} for k, v in items]}
    # A delegated attempt must not fall back to its parent's history.
    if name in ("history", "instance_history") and not db.execute(
        """SELECT 1 FROM root_task r WHERE (r.scope_id,r.root_id)=(%s,%s)
           AND %s=(SELECT min(t.task_id) FROM task t WHERE
                (t.scope_id,t.root_id,t.revision_no)=(r.scope_id,r.root_id,r.revision_no))""",
        (sid, int(turn.msg.root_id), turn.key[1]),
    ).fetchone():
        raise Denied
    if name in ("instance_history", "search_memory"):
        from app import memory
        if name == "instance_history":
            return memory.history(db, sid, int(turn.msg.root_id), rid,
                                  int(query.before) if query.before else None, query.limit)
        return memory.search(db, sid, rid, query.query, query.after or "", query.limit)
    if name == "history":
        rows = db.execute(
            """SELECT left(o.body,2048) FROM expert_output o JOIN event e
            USING(scope_id,task_id,attempt_no,event_id) JOIN task t USING(scope_id,task_id)
            JOIN root_task r USING(scope_id,root_id,revision_no)
            JOIN preset_release p USING(scope_id,resource_id,version)
            WHERE r.scope_id=%s AND e.kind='task.done' AND t.resource_id=%s AND p.available
              AND r.state='done' AND t.state='done' AND e.attempt_no=t.attempt_no
              AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
                    (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
              AND EXISTS (SELECT FROM root_task source WHERE (source.scope_id,source.root_id)=(%s,%s)
                AND source.conversation_id=r.conversation_id AND (to_jsonb(source)->>'instance_id')
                    IS NOT DISTINCT FROM (to_jsonb(r)->>'instance_id'))
            ORDER BY o.event_id DESC LIMIT 5""",
            (sid, rid, sid, int(turn.msg.root_id)),
        ).fetchall()
        return {"messages": [body for (body,) in reversed(rows)]}
    if (
        name in ("recall", "remember")
        and db.execute("SELECT to_regclass('public.agent_trial_memory')").fetchone()[0]
    ):
        (trial_id,) = db.execute(
            "SELECT trial_id FROM resource WHERE (scope_id,resource_id)=(%s,%s)",
            (sid, rid),
        ).fetchone()
        if trial_id is not None:
            return _trial_memory(turn, trial_id, name, query, call_id)
    if name == "recall":
        row = db.execute(
            """SELECT body,version FROM memory_records
              WHERE scope_id=%s AND resource_id=%s AND name=%s""",
            (sid, rid, query.key),
        ).fetchone()
        return {"value": row[0], "version": row[1]} if row else {"error": "not_found"}
    if name == "remember":
        key = (sid, rid, query.key)
        if not query.value.strip():
            return {"error": "invalid_arguments"}
        if query.expected_version == 0:
            row = db.execute(
                """INSERT INTO native_memory(scope_id,resource_id,name,body)
                VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING version""",
                (*key, query.value),
            ).fetchone()
        else:
            row = db.execute(
                """UPDATE native_memory m SET body=%s,version=m.version+1 FROM memory_records v
               WHERE (m.scope_id,m.resource_id,m.name,m.version)=(%s,%s,%s,%s)
                 AND (v.scope_id,v.resource_id,v.name)=(m.scope_id,m.resource_id,m.name) RETURNING m.version""",
                (query.value, *key, query.expected_version),
            ).fetchone()
        return {"version": row[0]} if row else {"error": "version_conflict"}
    raise Denied

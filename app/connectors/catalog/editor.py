from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.catalog.agents import draft_etag
from app.connectors import security
from app.identity import Rejected

from . import references, validate_binding
from .discovery import changes, problems


def catalog(db, scope, q, status, *, shared=False):
    rows = db.execute(
        """SELECT c.id,c.name,c.revision,count(p.version),count(p.version) FILTER (WHERE p.disabled_at IS NULL)
           FROM mcp_connection c LEFT JOIN mcp_publication p ON p.connection_id=c.id
           WHERE (c.org_id,c.workspace_id)=(%s,%s) AND c.scope_id IS NOT DISTINCT FROM %s
           GROUP BY c.id ORDER BY c.id DESC""",
        (scope.org_id, scope.workspace_id, None if shared else scope.scope_id),
    )
    items = []
    for key, name, rev, total, active in rows:
        state = "published" if active else ("disabled" if total else "draft")
        if q.casefold() in name.casefold() and status in (None, state):
            items.append(dict(id=str(key), name=name, revision=rev, published=bool(active), status=state))
    return {"items": items}


def load(db, scope, key, expected=None, *, shared=False):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """SELECT * FROM mcp_connection WHERE (id,org_id,workspace_id)=(%s,%s,%s)
               AND scope_id IS NOT DISTINCT FROM %s FOR UPDATE""",
            (int(key), scope.org_id, scope.workspace_id, None if shared else scope.scope_id),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此连接。")
    if expected is not None and expected != draft_etag(key, row["revision"]):
        raise Rejected(412, "stale_draft", "草稿已更新。请先保留本地修改，再重新打开。")
    return row


def version_row(db, key, version, *, shared=False):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """SELECT * FROM mcp_publication WHERE connection_id=%s AND version=%s
               AND (scope_id IS NULL)=%s""",
            (int(key), version, shared),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此版本。")
    return row


def public_config(draft):
    return {k: v for k, v in draft.items() if k != "credential_id"} | {
        "credential_version": draft["credential_version"]
    }


def summary(row):
    return dict(version=row["version"], name=row["name"], disabled=bool(row["disabled_at"]),
                references=[ref.model_dump() for ref in references(row)])


def detail(db, key, version, *, shared=False):
    row = version_row(db, key, version, shared=shared)
    return summary(row) | dict(id=str(key), draft=public_config(row["draft"]), report=row["report"])


def view(db, scope, key, *, shared=False):
    row = load(db, scope, key, shared=shared)
    draft = row["draft"]
    duplicates = db.execute(
        """SELECT name FROM mcp_connection WHERE (org_id,workspace_id)=(%s,%s)
           AND scope_id IS NOT DISTINCT FROM %s AND id<>%s
           AND draft->>'endpoint'=%s ORDER BY id""",
        (scope.org_id, scope.workspace_id, row["scope_id"], row["id"], draft["endpoint"]),
    ).fetchall()
    with db.cursor(row_factory=dict_row) as cur:
        versions = cur.execute(
            "SELECT * FROM mcp_publication WHERE connection_id=%s ORDER BY version DESC",
            (row["id"],),
        ).fetchall()
    check = row["report"] or {}
    report = check.get("snapshot")
    errors = problems(draft, report) if report else []
    if not check.get("current"):
        errors.append("请先检测当前配置。")
    else:
        try:
            validate_binding(db, scope, draft, report, shared=shared)
        except Rejected as exc:
            errors.append(str(exc))
    return dict(id=str(key), name=row["name"], revision=row["revision"], draft=public_config(draft),
                report=report, changes=check.get("changes"), verified=not errors, problems=errors,
                duplicates=[name for name, in duplicates],
                versions=[summary(v) | ({"impact": impact(db, key, v["version"], shared=True)} if shared else {})
                          for v in versions])


def insert(db, scope, name, draft, *, shared=False):
    key, = db.execute(
        """INSERT INTO mcp_connection(org_id,workspace_id,scope_id,name,draft)
           VALUES(%s,%s,%s,%s,%s) RETURNING id""",
        (scope.org_id, scope.workspace_id, None if shared else scope.scope_id, name, Jsonb(draft)),
    ).fetchone()
    return str(key)


def configure(db, scope, body, prior=None, *, shared=False):
    security.target(body.endpoint)
    draft = body.model_dump(exclude={"name", "token"})
    if prior and prior.get("protocol", "mcp") != body.protocol:
        raise Rejected(422, "invalid_input", "更改协议请新建连接。")
    if body.protocol == "a2a":
        security.target(body.card_url)
        for item in draft["capabilities"]:
            item.update(query="GetTask", stop="CancelTask" if body.allow_cancel else None, read=None)
        if body.auth == "none":
            if body.token is not None:
                raise Rejected(422, "invalid_input", "无鉴权连接不接受令牌。")
            if not prior or prior["auth"] != "none" or prior["endpoint"] != body.endpoint or not prior["credential_id"]:
                from secrets import token_urlsafe

                handle = security.store(db, scope, body.endpoint, token_urlsafe(), shared=shared)
                return draft | dict(credential_id=handle, credential_version=1)
        elif prior and prior["auth"] != "bearer" and body.token is None:
            raise Rejected(422, "binding_required", "请输入服务凭据。")
    else:
        draft = {k: draft[k] for k in ("endpoint", "timeout", "capabilities")}
    if body.token is not None:
        credential_id = security.store(db, scope, body.endpoint, body.token, shared=shared)
        return draft | dict(credential_id=credential_id, credential_version=1)
    if not prior or prior["endpoint"] != body.endpoint or not prior["credential_id"]:
        raise Rejected(422, "binding_required", "请为此地址输入服务凭据。")
    return draft | {k: prior[k] for k in ("credential_id", "credential_version")}


def change(db, scope, row, op, body, version=None, snapshot=None):
    key, draft, report = row["id"], row["draft"], row["report"]
    shared = row["scope_id"] is None
    if op == "copy":
        return insert(db, scope, body.name, draft | dict(credential_id=None, credential_version=None), shared=shared)
    if op == "delete":
        if row["tried"] or db.execute(
            "SELECT 1 FROM mcp_publication WHERE connection_id=%s", (key,)
        ).fetchone():
            raise Rejected(409, "mcp_in_use", "连接已有试跑、发布历史或引用。请停用相关版本。")
        db.execute("DELETE FROM mcp_connection WHERE id=%s", (key,))
        return None
    if op == "save":
        row["name"] = body.name
        updated = configure(db, scope, body, draft, shared=shared)
        if report and updated != draft:
            report["current"] = False
        draft = updated
    elif op == "restore":
        draft = version_row(db, key, version, shared=shared)["draft"]
        if report:
            report["current"] = False
    elif op == "detect":
        validate_binding(db, scope, draft, snapshot, shared=shared)
        prior = report["snapshot"] if report else None
        report = dict(current=True, snapshot=snapshot, changes=changes(prior, snapshot))
    elif op == "publish":
        validate_binding(db, scope, draft, snapshot, shared=shared)
        if draft.get("protocol") == "a2a":
            db.execute(
                """UPDATE mcp_publication SET disabled_at=clock_timestamp()
                   WHERE connection_id=%s AND disabled_at IS NULL""", (key,)
            )
        db.execute(
            """INSERT INTO mcp_publication(connection_id,version,org_id,workspace_id,scope_id,name,draft,report)
               VALUES(%s,(SELECT coalesce(max(version),0)+1 FROM mcp_publication WHERE connection_id=%s),
                      %s,%s,%s,%s,%s,%s)""",
            (key, key, scope.org_id, scope.workspace_id, row["scope_id"], body.name, Jsonb(draft), Jsonb(snapshot)),
        )
    elif op == "disable":
        version_row(db, key, version, shared=shared)
        db.execute(
            """UPDATE mcp_publication SET disabled_at=clock_timestamp()
               WHERE (connection_id,version)=(%s,%s) AND disabled_at IS NULL""",
            (key, version),
        )
    else:
        raise ValueError(op)
    db.execute(
        "UPDATE mcp_connection SET name=%s,revision=revision+1,draft=%s,report=%s WHERE id=%s",
        (row["name"], Jsonb(draft), Jsonb(report) if report else None, key),
    )
    return str(key)


def impact(db, key, version, *, shared):
    personal, count = db.execute("SELECT * FROM mcp_impact(%s,%s)", (int(key), version)).fetchone()
    if not shared:
        return {"personal": personal, "shared": count, "definitions": []}
    names = db.execute(
        """SELECT DISTINCT d.name FROM space_agent d
           JOIN space_agent_revision r USING(org_id,workspace_id,agent_id)
           WHERE r.content->'connection' @> %s AND
             (r.revision=d.revision OR EXISTS (
                 SELECT FROM space_agent_publication p WHERE
                 (p.org_id,p.workspace_id,p.agent_id,p.source_revision)=(r.org_id,r.workspace_id,r.agent_id,r.revision)
                 AND p.disabled_at IS NULL))
           ORDER BY d.name""",
        (Jsonb(dict(origin="shared", id=str(key), version=version)),),
    ).fetchall()
    return {"personal": personal, "shared": count, "definitions": [name for name, in names]}


def member_view(row):
    report = row["report"]
    capabilities = []
    for item in row["draft"]["capabilities"]:
        tool = report["tools"][item["tool"]]
        schema = tool["parameters"]
        fields = item["fields"]
        visible = {
            "type": "object", "additionalProperties": False,
            "properties": {field: schema["properties"][field] for field in fields},
            "required": [name for name in schema.get("required", []) if name in fields],
        }
        capabilities.append({
            "tool": item["tool"], "fields": fields, "read_only": tool["read_only"],
            "parameters": visible, "result": tool["result"],
            "actions": ["submit", *(op for op in ("query", "read", "stop") if item[op])],
        })
    return summary(row) | dict(
        id=str(row["connection_id"]), protocol=row["draft"].get("protocol", "mcp").upper(), protocol_version=report["protocol_version"],
        subject=report["subject"], capabilities=capabilities,
    )


def published(db, scope, q, status):
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """SELECT * FROM mcp_publication WHERE (org_id,workspace_id)=(%s,%s)
               AND scope_id IS NULL ORDER BY connection_id DESC,version DESC""",
            (scope.org_id, scope.workspace_id),
        ).fetchall()
    return {"items": [
        member_view(row) for row in rows
        if q.casefold() in row["name"].casefold()
        and status in (None, "disabled" if row["disabled_at"] else "published")
    ]}

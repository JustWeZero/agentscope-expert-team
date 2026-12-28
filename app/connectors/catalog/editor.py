from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.catalog.agents import draft_etag
from app.connectors import security
from app.identity import Rejected

from . import references, validate_binding
from .discovery import changes, problems


def catalog(db, scope, q):
    rows = db.execute(
        """SELECT id,name,revision,EXISTS (SELECT FROM mcp_publication WHERE connection_id=id
                     AND disabled_at IS NULL) FROM mcp_connection WHERE scope_id=%s ORDER BY id DESC""",
        (scope.scope_id,),
    )
    return {"items": [dict(id=str(key), name=name, revision=rev, published=published)
                      for key, name, rev, published in rows if q.casefold() in name.casefold()]}


def load(db, scope, key, expected=None):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "SELECT * FROM mcp_connection WHERE id=%s AND scope_id=%s FOR UPDATE",
            (int(key), scope.scope_id),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此连接。")
    if expected is not None and expected != draft_etag(key, row["revision"]):
        raise Rejected(412, "stale_draft", "草稿已更新。请先保留本地修改，再重新打开。")
    return row


def version_row(db, key, version):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "SELECT * FROM mcp_publication WHERE connection_id=%s AND version=%s",
            (int(key), version),
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此版本。")
    return row


def public_config(draft):
    return {k: draft[k] for k in ("endpoint", "timeout", "capabilities")} | {
        "credential_version": draft["credential_version"]
    }


def summary(row):
    return dict(version=row["version"], name=row["name"], disabled=bool(row["disabled_at"]),
                references=[ref.model_dump() for ref in references(row)])


def detail(db, key, version):
    row = version_row(db, key, version)
    return summary(row) | dict(id=str(key), draft=public_config(row["draft"]), report=row["report"])


def view(db, scope, key):
    row = load(db, scope, key)
    draft = row["draft"]
    duplicates = db.execute(
        """SELECT name FROM mcp_connection WHERE scope_id=%s AND id<>%s
           AND draft->>'endpoint'=%s ORDER BY id""",
        (scope.scope_id, row["id"], draft["endpoint"]),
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
            validate_binding(db, scope, draft, report)
        except Rejected as exc:
            errors.append(str(exc))
    return dict(id=str(key), name=row["name"], revision=row["revision"], draft=public_config(draft),
                report=report, changes=check.get("changes"), verified=not errors, problems=errors,
                duplicates=[name for name, in duplicates], versions=[summary(v) for v in versions])


def insert(db, scope, name, draft):
    key, = db.execute(
        """INSERT INTO mcp_connection(org_id,workspace_id,scope_id,name,draft)
           VALUES(%s,%s,%s,%s,%s) RETURNING id""",
        (scope.org_id, scope.workspace_id, scope.scope_id, name, Jsonb(draft)),
    ).fetchone()
    return str(key)


def configure(db, scope, body, prior=None):
    security.target(body.endpoint)
    draft = body.model_dump(exclude={"name", "token"})
    if body.token is not None:
        credential_id = security.store(db, scope, body.endpoint, body.token)
        return draft | dict(credential_id=credential_id, credential_version=1)
    if not prior or prior["endpoint"] != body.endpoint or not prior["credential_id"]:
        raise Rejected(422, "binding_required", "请为此地址输入服务凭据。")
    return draft | {k: prior[k] for k in ("credential_id", "credential_version")}


def change(db, scope, row, op, body, version=None, snapshot=None):
    key, draft, report = row["id"], row["draft"], row["report"]
    if op == "copy":
        return insert(db, scope, body.name, draft | dict(credential_id=None, credential_version=None))
    if op == "delete":
        if row["tried"] or db.execute(
            "SELECT 1 FROM mcp_publication WHERE connection_id=%s", (key,)
        ).fetchone():
            raise Rejected(409, "mcp_in_use", "连接已有试跑、发布历史或引用。请停用相关版本。")
        db.execute("DELETE FROM mcp_connection WHERE id=%s", (key,))
        return None
    if op == "save":
        row["name"] = body.name
        updated = configure(db, scope, body, draft)
        if report and updated != draft:
            report["current"] = False
        draft = updated
    elif op == "restore":
        draft = version_row(db, key, version)["draft"]
        if report:
            report["current"] = False
    elif op == "detect":
        validate_binding(db, scope, draft, snapshot)
        prior = report["snapshot"] if report else None
        report = dict(current=True, snapshot=snapshot, changes=changes(prior, snapshot))
    elif op == "publish":
        validate_binding(db, scope, draft, snapshot)
        db.execute(
            """INSERT INTO mcp_publication(connection_id,version,org_id,workspace_id,scope_id,name,draft,report)
               VALUES(%s,(SELECT coalesce(max(version),0)+1 FROM mcp_publication WHERE connection_id=%s),
                      %s,%s,%s,%s,%s,%s)""",
            (key, key, scope.org_id, scope.workspace_id, scope.scope_id, body.name, Jsonb(draft), Jsonb(snapshot)),
        )
    elif op == "disable":
        version_row(db, key, version)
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

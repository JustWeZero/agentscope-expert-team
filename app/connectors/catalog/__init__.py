from app.connectors import security
from app.identity import Rejected
from contracts.agents import ConnectionRef, Option

from .discovery import inspect_peer as inspect_peer


def references(row):
    for item in row["draft"]["capabilities"]:
        tool = item["tool"]
        yield ConnectionRef(
            origin="personal", id=str(row["connection_id"]), version=row["version"],
            tool=tool, fingerprint=row["report"]["tools"][tool]["fingerprint"],
        )


def validate_binding(db, scope, draft, report):
    fingerprint = security.check(
        db, scope, draft["endpoint"], draft["credential_id"], draft["credential_version"]
    )
    if fingerprint != report["endpoint_fingerprint"]:
        raise Rejected(409, "mcp_changed", "端点或证书已变更，请重新绑定凭据并检测。")


def resolve(db, scope, ref: ConnectionRef, *, for_shared=False) -> tuple[dict, dict]:
    """Lock the exact published binding inside the caller's short scoped transaction."""
    if for_shared or not isinstance(ref, ConnectionRef) or ref.origin != "personal":
        raise Rejected(404, "not_found", "找不到此连接版本。")
    row = db.execute(
        """SELECT draft,report FROM mcp_publication
           WHERE (scope_id,connection_id,version)=(%s,%s,%s)""",
        (scope.scope_id, int(ref.id), ref.version),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此连接版本。")
    draft, report = row
    if (not any(cap["tool"] == ref.tool for cap in draft["capabilities"])
            or report["tools"][ref.tool]["fingerprint"] != ref.fingerprint
            or not db.execute("SELECT lock_mcp_publication(%s,%s)", (int(ref.id), ref.version)).fetchone()[0]):
        raise Rejected(409, "mcp_changed", "所选能力已失效，请检查连接版本。")
    validate_binding(db, scope, draft, report)
    return draft, report


def options(db, scope, *, for_shared=False) -> list[Option[ConnectionRef]]:
    from psycopg.rows import dict_row

    if for_shared:
        return []
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """SELECT connection_id,version,name,draft,report FROM mcp_publication
               WHERE scope_id=%s AND disabled_at IS NULL ORDER BY connection_id DESC,version DESC""",
            (scope.scope_id,),
        ).fetchall()
    choices = []
    for row in rows:
        draft, report = row["draft"], row["report"]
        try:
            validate_binding(db, scope, draft, report)
        except Rejected:
            continue
        for ref, item in zip(references(row), draft["capabilities"], strict=True):
            choices.append(Option[ConnectionRef](
                ref=ref, label=f'{row["name"]} · {ref.tool}', kind="external", tool_names=[ref.tool],
                capabilities=["invoke", *(op for op in ("query", "read", "stop") if item[op])],
                recipients=[report["subject"]], external_targets=[draft["endpoint"]],
                writable_objects=[] if report["tools"][ref.tool]["read_only"] else [ref.tool],
            ))
    return choices

from psycopg.rows import dict_row

from app.connectors import security
from app.identity import Rejected
from contracts.agents import ConnectionRef, Option

from .discovery import inspect_peer as inspect_peer


def references(row):
    for item in row["draft"]["capabilities"]:
        tool = item["tool"]
        yield ConnectionRef(
            origin="shared" if row["scope_id"] is None else "personal",
            id=str(row["connection_id"]), version=row["version"],
            tool=tool, fingerprint=row["report"]["tools"][tool]["fingerprint"],
        )


def validate_binding(db, scope, draft, report, *, shared=False):
    fingerprint = security.check(
        db, scope, draft["endpoint"], draft["credential_id"], draft["credential_version"], shared=shared
    )
    if fingerprint != report["endpoint_fingerprint"]:
        raise Rejected(409, "mcp_changed", "端点或证书已变更，请重新绑定凭据并检测。")


def resolve(db, scope, ref: ConnectionRef, *, for_shared=False) -> tuple[dict, dict]:
    """Lock the exact published binding inside the caller's short scoped transaction."""
    if (not isinstance(ref, ConnectionRef) or ref.origin not in ("personal", "shared")
            or (for_shared and ref.origin != "shared")):
        raise Rejected(404, "not_found", "找不到此连接版本。")
    row = db.execute(
        """SELECT draft,report FROM mcp_publication
           WHERE (org_id,workspace_id,connection_id,version)=(%s,%s,%s,%s)
             AND scope_id IS NOT DISTINCT FROM %s""",
        (scope.org_id, scope.workspace_id, int(ref.id), ref.version,
         None if ref.origin == "shared" else scope.scope_id),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此连接版本。")
    draft, report = row
    if (not any(cap["tool"] == ref.tool for cap in draft["capabilities"])
            or report["tools"][ref.tool]["fingerprint"] != ref.fingerprint
            or not db.execute("SELECT lock_mcp_publication(%s,%s)", (int(ref.id), ref.version)).fetchone()[0]):
        raise Rejected(409, "mcp_changed", "所选能力已失效，请检查连接版本。")
    validate_binding(db, scope, draft, report, shared=ref.origin == "shared")
    return draft, report


def options(db, scope, *, for_shared=False) -> list[Option[ConnectionRef]]:
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """SELECT scope_id,connection_id,version,name,draft,report FROM mcp_publication
               WHERE (org_id,workspace_id)=(%s,%s) AND (scope_id IS NULL OR scope_id=%s)
                 AND disabled_at IS NULL ORDER BY connection_id DESC,version DESC""",
            (scope.org_id, scope.workspace_id, None if for_shared else scope.scope_id),
        ).fetchall()
    choices = []
    for row in rows:
        draft, report = row["draft"], row["report"]
        try:
            validate_binding(db, scope, draft, report, shared=row["scope_id"] is None)
        except Rejected:
            continue
        for ref, item in zip(references(row), draft["capabilities"], strict=True):
            card = report.get("card")
            skill = card["skills"][report["tools"][ref.tool]["skill"]] if card else None
            choices.append(Option[ConnectionRef](
                ref=ref, label=(f'A2A · {row["name"]} · {ref.tool} · v{ref.version}'
                                if "card" in report else f'{row["name"]} · {ref.tool}'), kind="external", protocol="A2A" if "card" in report else "MCP", tool_names=[ref.tool],
                modalities=list(dict.fromkeys(skill["input_modes"] + skill["output_modes"])) if skill else [],
                capabilities=["invoke", *(op for op in ("query", "read", "stop") if item[op])],
                purpose=skill["description"] if skill else None,
                recipients=[report["subject"]],
                external_targets=[report["subject"] if ref.origin == "shared" else draft["endpoint"]],
                writable_objects=[] if report["tools"][ref.tool]["read_only"] else [ref.tool],
            ))
    return choices

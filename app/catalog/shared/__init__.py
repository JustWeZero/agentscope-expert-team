"""A workspace owns definitions. Only a member can acquire a runtime binding."""

from psycopg.errors import NoDataFound
from psycopg.rows import dict_row

from app.access import Shared, allowed
from app.catalog import agents
from app.catalog.agents.options import _builtin, _models
from app.catalog.releases import bindings
from app.identity import Rejected
from contracts.agents import AgentContent, AgentItem, AgentOptions, Option, ResourceRef
from contracts.models import Blocked
from contracts.tools.mcp import SkillRef
from contracts.tools.native import SPECS


def enabled(db, user):
    return user.spaces[user.scope.workspace_id].kind != "personal" and bool(
        db.execute("SELECT to_regclass('public.space_agent_items')").fetchone()[0]
    )


def require(db, user, manage):
    s = user.scope
    if not allowed(
        user, "edit" if manage else "read", Shared(s.org_id, s.workspace_id, True)
    ):
        raise Rejected(
            403, "forbidden", "请进入共享或公共空间。管理共享定义需要本空间管理员权限。"
        )
    db.execute("SELECT set_config('app.scope_id',%s,true)", (str(s.scope_id),))
    if not db.execute(
        "SELECT in_space(%s,%s,%s)", (s.org_id, s.workspace_id, manage)
    ).fetchone()[0]:
        raise Rejected(403, "forbidden", "当前身份已无此权限，请重新打开空间。")


def rows(db):
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            "SELECT * FROM space_agent_items ORDER BY agent_id DESC,version DESC"
        ).fetchall()


def publication(row):
    return AgentItem(
        id=str(row["agent_id"]),
        name=row["summary"]["name"],
        kind=row["kind"],
        origin="shared",
        status="published",
        version=row["version"],
        can_edit=False,
    )


def summary(row):
    doc = row["summary"]
    return {
        **publication(row).model_dump(mode="json"),
        "release_name": row["release_name"],
        "created_at": row["created_at"],
        "responsibilities": doc["responsibilities"],
        "limits": doc["limits"],
        "available": row["available"],
        "is_default": row["preferred"],
        "status": "disabled" if row["disabled"] else "published",
        "actions": (
            ["mention", "candidate"] if row["kind"] in ("native", "external") else ["supervisor"]
        )
        if row["available"]
        else [],
    }


def additions(db, result, items):
    for pid, version, name, digest, description in db.execute(
        "SELECT package_id,version,name,fingerprint,description FROM space_skill_items ORDER BY name,version DESC"
    ):
        result.skills.append(
            Option[SkillRef](
                ref=SkillRef(
                    package_id=str(pid), version=version, name=name, fingerprint=digest
                ),
                label="空间 · " + name,
                modalities=["文本"],
                capabilities=[description] if description else [],
            )
        )
    for row in items:
        if row["kind"] not in ("native", "external") or not row["available"]:
            continue
        content = AgentContent.model_validate(row["summary"])
        _, unavailable = agents._visible(agents._selected(content), result)
        if not unavailable:
            ref = ResourceRef(
                origin="shared", id=str(row["agent_id"]), version=row["version"]
            )
            result.candidates.append(
                agents.candidate_option(ref, content.name, row["kind"], content, result)
            )
    return result


def options(db, user, items=None):
    from app.connectors.catalog import options as connections

    result = AgentOptions(
        connections=connections(db, user.scope, for_shared=True),
        models=list(_models(db, user)), tools=[_builtin(name) for name in SPECS]
    )
    return additions(db, result, items if items is not None else rows(db))


def catalog(db, user, *, query="", kind=None, status=None):
    manage = user.spaces[user.scope.workspace_id].is_admin
    items = rows(db)
    result = []
    if manage:
        for aid, title, typ, revision in db.execute(
            "SELECT agent_id,name,kind,revision FROM space_agent ORDER BY agent_id DESC"
        ):
            result.append(
                AgentItem(
                    id=str(aid),
                    name=title,
                    kind=typ,
                    revision=revision,
                    origin="shared",
                    status="draft",
                    can_edit=True,
                ).model_dump(mode="json")
            )
    result.extend(summary(item) for item in items if manage or not item["disabled"])
    return {
        "manage": manage,
        "options": options(db, user, items),
        "items": [
            i
            for i in result
            if query.casefold() in i["name"].casefold()
            and (not kind or i["kind"] == kind)
            and (not status or i["status"] == status)
        ],
    }


def activate(db, user):
    """Materialize missing signed member references before returning chat targets."""
    if not enabled(db, user):
        return
    refs = db.execute(
        """SELECT i.agent_id,i.version,i.summary FROM space_agent_items i
           WHERE i.available AND NOT EXISTS (SELECT FROM space_agent_reference x
             WHERE (x.scope_id,x.agent_id,x.version)=(%s,i.agent_id,i.version))
           ORDER BY i.agent_id,i.version""",
        (user.scope.scope_id,),
    ).fetchall()
    signatures = {}
    for aid, version, raw in refs:
        try:
            with db.transaction():
                if raw.get("connection"):
                    db.execute("SELECT bind_space_mcp(%s,%s)", (aid, version))
                    continue
                model = ResourceRef.model_validate(raw["model"])
                if model not in signatures:
                    signatures[model] = bindings._signature(db, user.scope, model)
                db.execute(
                    "SELECT bind_space_definition(%s,%s,%s)",
                    (aid, version, signatures[model]),
                )
        except (NoDataFound, Blocked, Rejected):
            # The model may have been disabled between listing and binding.
            continue


def unavailable_default(db, user, items):
    if any(item["is_default"] for item in items) or not enabled(db, user):
        return False
    return db.execute(
        "SELECT EXISTS (SELECT FROM space_agent_items WHERE preferred)"
    ).fetchone()[0]


def missing():
    return Rejected(404, "not_found", "当前空间找不到这个智能体或发布版本。")


def member_view(db, key, version):
    row = next(
        (r for r in rows(db) if (r["agent_id"], r["version"]) == (key, version)), None
    )
    if row is None or row["disabled"]:
        raise missing()
    return summary(row)

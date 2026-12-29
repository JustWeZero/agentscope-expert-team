"""Private agent drafts and projections of currently authorized references."""

import json
from collections.abc import Callable
from hashlib import sha256

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.identity import Identity, Rejected
from contracts.agents import (
    AgentContent,
    AgentItem,
    AgentKind,
    AgentOptions,
    CreateAgent,
    DraftView,
    Option,
    PermissionSummary,
    ResourceRef,
)

OptionsLoader = Callable[[Connection, Identity], AgentOptions]
PublishedLoader = Callable[[Connection, Identity], list[AgentItem]]


def lock_drafts(db: Connection, scope_id: int) -> None:
    """Serialize writes before locking any draft, including a change of default supervisor."""
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('agent-drafts:' || %s::text,0))",
        (scope_id,),
    )


def draft_etag(agent_id: str, revision: int) -> str:
    return f'"draft:{agent_id}:{revision}"'


def _items(db: Connection, scope_id: int) -> list[tuple[AgentItem, dict]]:
    result = db.execute(
        """SELECT d.agent_id,d.kind,d.revision,r.name,r.content FROM agent_draft d
           JOIN agent_draft_revision r USING(scope_id,agent_id,revision)
           WHERE d.scope_id=%s ORDER BY d.agent_id DESC""",
        (scope_id,),
    )
    return [
        (
            AgentItem(
                id=str(agent_id),
                name=name,
                kind=kind,
                revision=revision,
                origin="personal",
                status="draft",
                can_edit=True,
            ),
            content,
        )
        for agent_id, kind, revision, name, content in result
    ]


def _with_draft_candidates(
    options: AgentOptions, items: list[tuple[AgentItem, dict]]
) -> AgentOptions:
    own = []
    for item, raw in items:
        if item.kind == "supervisor":
            continue
        own.append(
            candidate_option(
                ResourceRef(origin="personal", id=item.id, version=None),
                item.name,
                item.kind,
                AgentContent.model_validate(raw),
                options,
            )
        )
    return options.model_copy(update={"candidates": own + options.candidates})


def candidate_option(
    ref: ResourceRef,
    name: str,
    kind: AgentKind,
    content: AgentContent,
    options: AgentOptions,
) -> Option[ResourceRef]:
    visible, unavailable = _visible(_selected(content), options)
    summary = _summarize(visible, unavailable)
    return Option[ResourceRef](
        ref=ref,
        label=name,
        kind=kind,
        purpose=content.responsibilities or next((item.purpose for item in visible if item.purpose), None),
        protocol=next((item.protocol for item in visible if item.protocol), None),
        tool_names=[content.connection.tool] if hasattr(content.connection, 'tool') else [tool.name for tool in content.tools],
        capabilities=list(dict.fromkeys(
            f"{option.label} · 第 {option.package_source.version} 版"
            if option.package_source else option.label
            for option in visible
        )),
        modalities=summary.modalities,
        writable_objects=summary.writable_objects,
        recipients=list(dict.fromkeys([name, *summary.recipients])),
        external_targets=summary.external_targets,
    )


def available_options(
    db: Connection, user: Identity, load_options: OptionsLoader
) -> AgentOptions:
    return _with_draft_candidates(
        load_options(db, user), _items(db, user.scope.scope_id)
    )


def catalog(
    db: Connection,
    user: Identity,
    load_options: OptionsLoader,
    load_published: PublishedLoader,
):
    own = _items(db, user.scope.scope_id)
    return {
        "items": [item for item, _ in own] + load_published(db, user),
        "options": _with_draft_candidates(load_options(db, user), own),
    }


def _selected(content: AgentContent) -> dict:
    return {
        "models": (content.model,) if content.model is not None else (),
        "connections": tuple(ref for ref in (content.connection, content.job_connection) if ref),
        "tools": content.tools,
        "skills": content.skills,
        "candidates": content.candidates,
    }


def _project(
    db: Connection,
    user: Identity,
    content: AgentContent,
    load_options: OptionsLoader,
    previous: dict | None = None,
) -> PermissionSummary:
    selected = _selected(content)
    if not any(selected.values()):
        return PermissionSummary()
    options = available_options(db, user, load_options)
    return _summarize(*_visible(selected, options, previous))


def _visible(selected: dict, options: AgentOptions, previous: dict | None = None):
    visible: list[Option] = []
    unavailable = 0
    for category, refs in selected.items():
        authorized = {item.ref: item for item in getattr(options, category)}
        for ref in refs:
            option = authorized.get(ref)
            if option is not None:
                visible.append(option)
            elif previous is None or ref in previous.get(category, ()):
                unavailable += 1
            else:
                raise Rejected(
                    409,
                    "reference_unavailable",
                    "所选依赖已不可用，请刷新目录后重新选择。",
                )
    return visible, unavailable


def _summarize(visible: list[Option], unavailable: int) -> PermissionSummary:
    def summary(field):
        return list(
            dict.fromkeys(value for item in visible for value in getattr(item, field))
        )

    return PermissionSummary(
        modalities=summary("modalities"),
        writable_objects=summary("writable_objects"),
        recipients=summary("recipients"),
        external_targets=summary("external_targets"),
        unavailable=unavailable,
    )


def _load(db: Connection, scope_id: int, agent_id: int, *, lock: bool = False):
    row = db.execute(
        """SELECT d.kind,d.revision,r.content FROM agent_draft d
           JOIN agent_draft_revision r USING(scope_id,agent_id,revision)
           WHERE d.scope_id=%s AND d.agent_id=%s"""
        + (" FOR UPDATE OF d" if lock else ""),
        (scope_id, agent_id),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此草稿，请检查当前空间。")
    kind, revision, content = row
    return kind, revision, AgentContent.model_validate(content)


def _snapshot(
    db: Connection, scope_id: int, agent_id: int, revision: int, content: AgentContent
) -> None:
    db.execute(
        """INSERT INTO agent_draft_revision(scope_id,agent_id,revision,name,content)
           VALUES (%s,%s,%s,%s,%s)""",
        (
            scope_id,
            agent_id,
            revision,
            content.name,
            Jsonb(content.model_dump(mode="json")),
        ),
    )


def _advance(
    db: Connection, scope_id: int, agent_id: int, revision: int, content: AgentContent
) -> int:
    updated = db.execute(
        """UPDATE agent_draft SET revision=revision+1,is_default=%s
           WHERE scope_id=%s AND agent_id=%s AND revision=%s RETURNING revision""",
        (content.is_default, scope_id, agent_id, revision),
    ).fetchone()
    if not updated:
        raise Rejected(412, "draft_changed", "草稿已更新，请刷新后合并修改。")
    _snapshot(db, scope_id, agent_id, updated[0], content)
    return updated[0]


def _move_default(
    db: Connection, scope_id: int, replacement: int | None = None
) -> None:
    row = db.execute(
        """SELECT d.agent_id,d.revision,r.content FROM agent_draft d
           JOIN agent_draft_revision r USING(scope_id,agent_id,revision)
           WHERE d.scope_id=%s AND d.is_default AND d.agent_id IS DISTINCT FROM %s
           FOR UPDATE OF d""",
        (scope_id, replacement),
    ).fetchone()
    if row:
        agent_id, revision, raw = row
        content = AgentContent.model_validate(raw).model_copy(
            update={"is_default": False}
        )
        _advance(db, scope_id, agent_id, revision, content)


def create(
    db: Connection,
    user: Identity,
    body: CreateAgent,
    key: str,
    load_options: OptionsLoader,
) -> str:
    scope_id = user.scope.scope_id
    data = body.model_dump(mode="json")
    content_hash = sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).digest()
    key_hash = sha256(key.encode("ascii")).digest()
    lock_drafts(db, scope_id)
    existing = db.execute(
        "SELECT agent_id,create_hash FROM agent_draft WHERE scope_id=%s AND create_key=%s",
        (scope_id, key_hash),
    ).fetchone()
    if existing:
        if existing[1] != content_hash:
            raise Rejected(
                409, "idempotency_conflict", "消息键已用于其他草稿，请核对原请求。"
            )
        return str(existing[0])

    content = body.new_content()
    _project(db, user, content, load_options, {})
    if content.is_default:
        _move_default(db, scope_id)
    (agent_id,) = db.execute(
        """INSERT INTO agent_draft(scope_id,kind,is_default,create_key,create_hash)
           VALUES (%s,%s,%s,%s,%s) RETURNING agent_id""",
        (scope_id, body.kind, content.is_default, key_hash, content_hash),
    ).fetchone()
    _snapshot(db, scope_id, agent_id, 1, content)
    return str(agent_id)


def draft(
    db: Connection, user: Identity, agent_id: int, load_options: OptionsLoader
) -> DraftView:
    kind, revision, content = _load(db, user.scope.scope_id, agent_id)
    return DraftView(
        id=str(agent_id),
        kind=kind,
        revision=revision,
        content=content,
        permissions=_project(db, user, content, load_options),
    )


def save(
    db: Connection,
    user: Identity,
    agent_id: int,
    expected: str,
    content: AgentContent,
    load_options: OptionsLoader,
) -> DraftView:
    scope_id = user.scope.scope_id
    lock_drafts(db, scope_id)
    kind, revision, previous = _load(db, scope_id, agent_id, lock=True)
    if expected != draft_etag(str(agent_id), revision):
        raise Rejected(412, "draft_changed", "草稿已更新，请刷新后合并修改。")
    try:
        content.check_kind(kind)
    except ValueError:
        raise Rejected(422, "invalid_input", "此智能体类型不支持所选设置。") from None
    permissions = _project(db, user, content, load_options, _selected(previous))
    if content.is_default:
        _move_default(db, scope_id, agent_id)
    revision = _advance(db, scope_id, agent_id, revision, content)
    return DraftView(
        id=str(agent_id),
        kind=kind,
        revision=revision,
        content=content,
        permissions=permissions,
    )

"""Workspace capability packages, immutable releases and expert pins."""

from dataclasses import dataclass, replace

from psycopg import Connection, errors
from psycopg.types.json import Jsonb

from app.identity import Rejected
from app.skills.packages import Manifest, Skill, Tool
from app.storage import Scope
from contracts.tools.mcp import SkillRef, ToolRef


class CapabilityDenied(PermissionError):
    pass


@dataclass(frozen=True)
class Binding:
    ref: ToolRef
    source_id: int
    source_version: int
    endpoint: str
    credential_variable: str | None
    tool: Tool

    @property
    def id(self) -> int:
        return self.source_id

    @property
    def version(self) -> int:
        return self.source_version

    @property
    def source(self) -> str:
        return call_source(self.ref)


def call_source(ref: ToolRef) -> str:
    return f"mcp:{ref.package_id}:{ref.version}:{ref.name}:{ref.fingerprint}"


def _metadata(row) -> dict:
    package_id, revision, enabled, active, draft = row
    return {
        "package_id": str(package_id), "revision": revision, "enabled": enabled,
        "active_version": active, **Manifest.model_validate(draft).metadata(),
    }


_COLUMNS = "package_id,revision,enabled,active_version,draft"


def inventory(db: Connection, scope: Scope) -> list[dict]:
    db.execute("SELECT sync_public_capabilities()")
    rows = db.execute(
        """SELECT p.package_id,p.revision,p.enabled,p.active_version,
                  CASE WHEN p.publisher_scope_id IS NULL THEN p.draft ELSE r.manifest END,
                  p.publisher_scope_id IS NULL, m.principal_id,
                  w.kind='public' AND r.version IS NOT NULL AND NOT r.drifted
           FROM capability_package p
           JOIN identity_membership m ON m.scope_id=coalesce(p.publisher_scope_id,p.scope_id)
           JOIN workspace w USING(org_id,workspace_id)
           LEFT JOIN capability_release r
             ON (r.scope_id,r.package_id,r.version)=(p.scope_id,p.package_id,p.active_version)
           WHERE p.scope_id=%s AND p.removed_at IS NULL AND NOT p.space_pin
             AND (p.publisher_scope_id IS NULL OR
                  (p.enabled AND m.enabled AND w.kind='public' AND NOT r.drifted))
           ORDER BY p.name,p.package_id""",
        (scope.scope_id,),
    ).fetchall()
    items = []
    for *row, own, owner, shared in rows:
        item = _metadata(row)
        if not own:
            item["requires_credential"] = bool(item["credential_variable"])
            item["credential_variable"] = None
        items.append(dict(item, can_manage=own, owner_id=str(owner), shared=shared))
    return items


def archive(db: Connection, scope: Scope, package_id: int, digest: str) -> bytes:
    row = db.execute(
        """SELECT a.content FROM skill_archive a
           JOIN capability_package p ON (coalesce(p.publisher_scope_id,p.scope_id),p.package_id)
               =(a.scope_id,a.package_id)
           JOIN capability_release r
             ON (r.scope_id,r.package_id,r.version)=(p.scope_id,p.package_id,p.active_version)
           WHERE (p.scope_id,p.package_id,a.digest)=(%s,%s,%s)
             AND p.enabled AND p.removed_at IS NULL AND NOT r.drifted
             AND r.manifest #>> '{skills,0,archive,digest}'=%s""",
        (scope.scope_id, package_id, bytes.fromhex(digest), digest),
    ).fetchone()
    if not row:
        raise CapabilityDenied("skill archive unavailable")
    return row[0]


def install(db: Connection, scope: Scope, manifest: Manifest, content: bytes | None = None) -> dict:
    try:
        row = db.execute(
            f"""INSERT INTO capability_package(scope_id,name,draft)
                VALUES (%s,%s,%s) RETURNING {_COLUMNS}""",
            (scope.scope_id, manifest.name, Jsonb(manifest.model_dump(mode="json"))),
        ).fetchone()
    except errors.UniqueViolation:
        raise Rejected(409, "duplicate_package", "当前工作空间已有同名个人包。") from None
    if content is not None:
        db.execute(
            """INSERT INTO skill_archive(scope_id,package_id,digest,content)
               VALUES (%s,%s,%s,%s)""",
            (scope.scope_id, row[0], bytes.fromhex(manifest.skills[0].archive.digest), content),
        )
    return _metadata(row)


def _lock(db: Connection, scope: Scope, package_id: int, revision: int):
    row = db.execute(
        f"""SELECT {_COLUMNS} FROM capability_package
            WHERE scope_id=%s AND package_id=%s AND publisher_scope_id IS NULL
              AND removed_at IS NULL FOR UPDATE""",
        (scope.scope_id, package_id),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到个人能力包。")
    if row[1] != revision:
        raise Rejected(409, "package_changed", "能力包已更新，请刷新后重试。")
    return row


def pending_remote(db: Connection, scope: Scope, package_id: int, revision: int) -> Manifest | None:
    _, _, enabled, active, draft = _lock(db, scope, package_id, revision)
    manifest = Manifest.model_validate(draft)
    if enabled and not active and manifest.tools:
        return manifest
    return None


def refresh(db: Connection, scope: Scope, package_id: int, revision: int, manifest: Manifest) -> dict:
    row = _lock(db, scope, package_id, revision)
    prior = Manifest.model_validate(row[4])
    if prior.name != manifest.name:
        raise Rejected(422, "invalid_package", "刷新须保留原有包名称。")
    if prior == manifest:
        return _metadata(row)
    current = db.execute(
        f"""UPDATE capability_package SET draft=%s,revision=revision+1,active_version=NULL
           WHERE scope_id=%s AND package_id=%s RETURNING {_COLUMNS}""",
        (Jsonb(manifest.model_dump(mode="json")), scope.scope_id, package_id),
    ).fetchone()
    return _metadata(current)


def _publish_source(db: Connection, scope: Scope, package_id: int, version: int, tool: Tool) -> None:
    db.execute(
        "SELECT publish_capability_source(%s,%s,%s,%s,%s)",
        (scope.scope_id, package_id, version, tool.spec.name,
         bytes.fromhex(tool.spec.fingerprint())),
    )


def publish(db: Connection, scope: Scope, package_id: int, revision: int) -> dict:
    row = _lock(db, scope, package_id, revision)
    if not row[2]:
        raise Rejected(409, "package_disabled", "请先启用能力包。")
    manifest = Manifest.model_validate(row[4])
    if row[3]:
        drift = db.execute(
            "SELECT drifted FROM capability_release WHERE (scope_id,package_id,version)=(%s,%s,%s)",
            (scope.scope_id, package_id, row[3]),
        ).fetchone()
        if drift == (False,):
            return _metadata(row)
        raise Rejected(409, "source_changed", "远端工具定义已变化，请先刷新能力包。")
    version, = db.execute(
        """SELECT coalesce(max(version),0)+1 FROM capability_release
           WHERE scope_id=%s AND package_id=%s""",
        (scope.scope_id, package_id),
    ).fetchone()
    db.execute(
        """INSERT INTO capability_release(scope_id,package_id,version,manifest) VALUES (%s,%s,%s,%s)""",
        (scope.scope_id, package_id, version, Jsonb(manifest.model_dump(mode="json"))),
    )
    for tool in manifest.tools:
        _publish_source(db, scope, package_id, version, tool)
    updated = db.execute(
        f"""UPDATE capability_package SET active_version=%s,revision=revision+1
            WHERE (scope_id,package_id)=(%s,%s) RETURNING {_COLUMNS}""",
        (version, scope.scope_id, package_id),
    ).fetchone()
    return _metadata(updated)


def enable(db: Connection, scope: Scope, package_id: int, revision: int, enabled: bool) -> dict:
    row = _lock(db, scope, package_id, revision)
    if row[2] == enabled:
        return _metadata(row)
    updated = db.execute(
        f"""UPDATE capability_package SET active_version=NULL,enabled=%s,revision=revision+1
            WHERE (scope_id,package_id)=(%s,%s) RETURNING {_COLUMNS}""",
        (enabled, scope.scope_id, package_id),
    ).fetchone()
    return _metadata(updated)


def remove(db: Connection, scope: Scope, package_id: int, revision: int) -> None:
    _lock(db, scope, package_id, revision)
    db.execute(
        """UPDATE capability_package SET active_version=NULL,enabled=false,removed_at=clock_timestamp()
           WHERE (scope_id,package_id)=(%s,%s)""",
        (scope.scope_id, package_id),
    )


def _active(db: Connection, scope: Scope, ref: ToolRef | SkillRef) -> Manifest:
    row = db.execute(
        """SELECT r.manifest
           FROM capability_release r JOIN capability_package p USING(scope_id,package_id)
           WHERE (r.scope_id,r.package_id,r.version)=(%s,%s,%s) AND p.active_version=r.version
             AND p.enabled AND p.removed_at IS NULL AND NOT r.drifted""",
        (scope.scope_id, int(ref.package_id), ref.version),
    ).fetchone()
    if not row:
        raise CapabilityDenied("capability unavailable")
    return Manifest.model_validate(row[0])


def definition(db: Connection, scope: Scope, ref: ToolRef) -> Binding:
    manifest = _active(db, scope, ref)
    tool = next((item for item in manifest.tools if item.spec.name == ref.name), None)
    if tool is None or tool.spec.fingerprint() != ref.fingerprint or not manifest.endpoint:
        raise CapabilityDenied("capability unavailable")
    row = db.execute(
        """SELECT source_id,source_version FROM capability_tool_source s
           JOIN resource_version v ON (v.scope_id,v.resource_id,v.version)=
               (s.scope_id,s.source_id,s.source_version)
           WHERE (s.scope_id,s.package_id,s.version,s.name)=(%s,%s,%s,%s)
             AND v.revoked_at IS NULL""",
        (scope.scope_id, int(ref.package_id), ref.version, ref.name),
    ).fetchone()
    if not row:
        raise CapabilityDenied("capability unavailable")
    return Binding(ref, *row, manifest.endpoint, manifest.credential_variable, tool)


def source(db: Connection, scope: Scope, ref: ToolRef) -> tuple[int, int]:
    binding = definition(db, scope, ref)
    return binding.source_id, binding.source_version


def skill(db: Connection, scope: Scope, ref: SkillRef) -> Skill:
    try:
        manifest = _active(db, scope, ref)
    except CapabilityDenied:
        if not db.execute("SELECT to_regclass('public.space_skill')").fetchone()[0]:
            raise
        row = db.execute(
            "SELECT read_space_skill(%s,%s,%s) WHERE current_setting('app.scope_id',true)=%s",
            (int(ref.package_id),ref.version,ref.fingerprint,str(scope.scope_id)),
        ).fetchone()
        if not row or not row[0]:
            raise
        entry = Skill.model_validate(row[0])
        if entry.name != ref.name or entry.fingerprint() != ref.fingerprint:
            raise
        return entry
    item = next((item for item in manifest.skills if item.name == ref.name), None)
    if item is None or item.fingerprint() != ref.fingerprint:
        raise CapabilityDenied("capability unavailable")
    return item


def with_preloaded_skills(db, scope, expert):
    """Compose private model instructions only, leaving the expert and guest state unchanged."""
    if not db.execute("SELECT to_regclass('public.capability_expert_pin')").fetchone()[0]:
        return expert
    _, refs = expert_refs(db, scope, expert.resource_id, expert.version)
    parts = [expert.instructions]
    for ref in refs:
        try:
            entry = skill(db, scope, ref)
        except CapabilityDenied:
            from contracts.models import Blocked

            raise Blocked("binding_revoked") from None
        if entry.load == "preload":
            parts.append(f"Skill {entry.name}\n{entry.text}")
    return replace(expert, instructions="\n\n".join(parts)) if len(parts) > 1 else expert


def catalog(db: Connection, scope: Scope, tool_refs: tuple[ToolRef, ...], skill_refs: tuple[SkillRef, ...] = ()) -> dict:
    tools, skills = [], []
    for ref in tool_refs:
        try:
            binding = definition(db, scope, ref)
        except CapabilityDenied:
            continue
        spec = binding.tool.spec
        item = {"ref": ref.model_dump(), "description": spec.description, "load": binding.tool.load}
        if binding.tool.load == "preload":
            item["definition"] = spec.declaration()
        tools.append(item)
    for ref in skill_refs:
        try:
            entry = skill(db, scope, ref)
        except CapabilityDenied:
            continue
        item = {"ref": ref.model_dump(), "description": entry.description, "load": entry.load}
        if entry.archive and entry.archive.files > 1:
            item["has_files"] = True
        if entry.load == "preload":
            item["text"] = entry.text
        skills.append(item)
    return {"tools": tools, "skills": skills}


def bind_expert(
    db: Connection, scope: Scope, expert_id: int, expert_version: int,
    tool_refs: tuple[ToolRef, ...], skill_refs: tuple[SkillRef, ...] = (),
) -> None:
    key = (scope.scope_id, expert_id, expert_version)
    if not db.execute(
        """SELECT 1 FROM resource r JOIN resource_version v USING(scope_id,resource_id)
           WHERE (v.scope_id,v.resource_id,v.version)=(%s,%s,%s) AND r.kind='agent' AND v.revoked_at IS NULL""",
        key,
    ).fetchone():
        raise CapabilityDenied("expert unavailable")
    if len({ref.name for ref in tool_refs}) != len(tool_refs):
        raise CapabilityDenied("duplicate tool name")
    for ref in tool_refs:
        definition(db, scope, ref)
    for ref in skill_refs:
        skill(db, scope, ref)
    db.execute(
        """INSERT INTO capability_expert_pin(scope_id,expert_id,expert_version,tool_refs,skill_refs)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (*key, Jsonb([ref.model_dump() for ref in tool_refs]), Jsonb([ref.model_dump() for ref in skill_refs])),
    )
    if expert_refs(db, scope, expert_id, expert_version) != (tool_refs, skill_refs):
        raise CapabilityDenied("expert capability binding already fixed")


def expert_refs(db: Connection, scope: Scope, expert_id: int, expert_version: int) -> tuple[tuple[ToolRef, ...], tuple[SkillRef, ...]]:
    row = db.execute(
        """SELECT tool_refs,skill_refs FROM capability_expert_pin
           WHERE (scope_id,expert_id,expert_version)=(%s,%s,%s)""",
        (scope.scope_id, expert_id, expert_version),
    ).fetchone()
    if not row:
        return (), ()
    return (
        tuple(ToolRef.model_validate(ref) for ref in row[0]),
        tuple(SkillRef.model_validate(ref) for ref in row[1]),
    )

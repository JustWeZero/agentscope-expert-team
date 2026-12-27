"""Workspace-owned releases and lazy member bindings for the native runner."""

import json
from hashlib import sha256
from uuid import uuid4

from psycopg.errors import NoDataFound
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.access import Shared, allowed, audit
from app.catalog.presets import Expert
from app.credentials import CredentialUnavailable, seal
from app.identity import Rejected
from app.models import releases
from app.models.network import targets
from contracts.models import Blocked


def require(db, user, manage):
    s = user.scope
    if not allowed(
        user, "edit" if manage else "read", Shared(s.org_id, s.workspace_id, True)
    ):
        raise Rejected(
            403, "forbidden", "请切换至公共或共享空间。管理模型需要本空间管理员权限。"
        )
    db.execute("SELECT set_config('app.scope_id',%s,true)", (str(s.scope_id),))


_READ = """SELECT r.*,status='verifying' AND verification_started <
           clock_timestamp()-interval '180 seconds' AS overdue,
           (SELECT count(*) FROM space_reference x WHERE
           (x.org_id,x.workspace_id,x.asset_id,x.source_version)=(r.org_id,r.workspace_id,r.asset_id,r.version)) AS refs
           FROM space_release r"""


def expand(row):
    return row | row["settings"]


def public(row):
    caps = []
    if row["report"]:
        caps = [row["protocol"], "stream" if row["stream"] else "json", "tools"]
    return dict(releases.public(row), capabilities=caps, references=row["refs"])


def catalog(db, user):
    admin = user.spaces[user.scope.workspace_id].is_admin
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(_READ + " ORDER BY id DESC").fetchall()
    models = [public(expand(row)) for row in rows]
    present = {item["provider"] for item in models}
    providers = [
        dict(id=p.id, label=p.label)
        for p in targets().values()
        if admin or p.id in present
    ]
    return dict(manage=admin, providers=providers, models=models)


def lookup(db, key, version=None, *, lock=False):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            _READ + " WHERE r.id=%s" + (" FOR UPDATE OF r" if lock else ""), (key,)
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "当前空间没有这个模型版本。")
    if version is not None and row["version"] != version:
        raise Rejected(409, "version_changed", "模型版本已变更，请刷新列表。")
    return expand(row)


def binding(row):
    return f"space-model:{row['org_id']}:{row['workspace_id']}:{row['route_ref']}:{row['credential_version']}:{row['content_hash'].hex()}"


def digest(settings, base):
    return sha256(
        json.dumps([settings, base], sort_keys=True, separators=(",", ":")).encode()
    ).digest()


def create(db, user, draft):
    s = user.scope
    target = releases.provider(draft.provider)
    name = draft.provider + "/" + draft.model
    tag = (s.org_id, s.workspace_id, name)
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (f"space:{s.org_id}:{s.workspace_id}:{name}",),
    )
    db.execute(
        """INSERT INTO space_resource(org_id,workspace_id,kind,name)
        VALUES (%s,%s,'model',%s) ON CONFLICT DO NOTHING""",
        tag,
    )
    asset = db.execute(
        """SELECT asset_id FROM space_resource WHERE org_id=%s AND workspace_id=%s
        AND kind='model' AND name=%s""",
        tag,
    ).fetchone()[0]
    settings = draft.model_dump(exclude={"credential"})
    version = db.execute(
        "SELECT coalesce(max(version),0)+1 FROM space_release WHERE asset_id=%s",
        (asset,),
    ).fetchone()[0]
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """INSERT INTO space_release(org_id,workspace_id,asset_id,version,settings,
           content_hash,base,route_ref,credential_version)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (
                s.org_id,
                s.workspace_id,
                asset,
                version,
                Jsonb(settings),
                digest(settings, target.base),
                target.base,
                uuid4(),
                uuid4(),
            ),
        ).fetchone()
    try:
        sealed = seal(draft.credential.get_secret_value(), binding(row))
    except CredentialUnavailable:
        raise Rejected(
            503, "credential_unavailable", "请部署方配置凭据加密密钥。"
        ) from None
    db.execute(
        "INSERT INTO space_credential VALUES (%s,%s)",
        (row["credential_version"], sealed),
    )
    audit(db, user, "api", "space_model.create", True, row["id"], version)
    return public(lookup(db, row["id"]))


def change(db, user, key, version, operation):
    current = lookup(db, key, version, lock=True)
    new = releases.next_status(current, operation)
    db.execute("UPDATE space_release SET status=%s,reason=NULL WHERE id=%s", (new, key))
    audit(db, user, "api", "space_model." + operation, True, key, version)
    return public(lookup(db, key))


def impact(db, key):
    lookup(db, key)
    refs, pending = db.execute(
        "SELECT * FROM space_model_impact(%s)", (key,)
    ).fetchone()
    return dict(references=refs, pending=pending)


def secret(db, key):
    return db.execute("SELECT space_model_secret(%s)", (key,)).fetchone()[0]


def connection(row, scope):
    if (scope.org_id, scope.workspace_id) != (
        row["org_id"],
        row["workspace_id"],
    ) or not row["sealed"]:
        raise Blocked("forbidden")
    if digest(row["settings"], row["base"]) != row["content_hash"]:
        raise Blocked("configuration_changed")
    return releases.open_gateway(row, scope, row["sealed"], binding(row))


def bind(db, user, key, version):
    row = lookup(db, key, version)
    if row["status"] != "published":
        raise Rejected(409, "invalid_state", "仅可绑定已发布的模型版本。")
    row["sealed"] = secret(db, key)
    try:
        gateway, route = connection(row, user.scope)
        signature = gateway.broker.signature(route)
    except Blocked:
        raise Rejected(
            409, "unavailable_model", "模型已不可用，请刷新列表或联系管理员。"
        ) from None
    try:
        model = db.execute(
            "SELECT copy_space_model(%s,%s)", (key, signature)
        ).fetchone()[0]
        expert = Expert(0, 1, uuid4(), model, 1, f"空间验证专家 #{key}")
        agent = db.execute(
            "SELECT attach_space_model(%s,%s,%s)",
            (key, expert.binding_ref, expert.digest(signature)),
        ).fetchone()[0]
    except NoDataFound:
        raise Rejected(409, "unavailable_model", "模型已停用，请刷新列表。") from None
    audit(db, user, "api", "space_model.bind", True, key, version)
    return dict(resource_id=str(agent), version=1)


def for_execution(db, scope, message, default):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """SELECT r.*,space_model_secret(r.id) AS sealed
            FROM model_binding b JOIN space_reference c
              ON (b.scope_id,b.model_id,b.model_version)=(c.scope_id,c.resource_id,c.version)
            LEFT JOIN space_release r ON (c.org_id,c.workspace_id,c.asset_id,c.source_version)=
              (r.org_id,r.workspace_id,r.asset_id,r.version) AND r.status='published'
            WHERE (b.scope_id,b.resource_id,b.version,b.binding_ref)=(%s,%s,%s,%s)""",
            (
                scope.scope_id,
                int(message.resource_id),
                message.version,
                message.binding_ref,
            ),
        ).fetchone()
        if row is None:
            personal = cur.execute(
                "SELECT * FROM bound_personal_model(%s)", (message.binding_ref,)
            ).fetchone()
            if personal is None:
                from app.catalog.distribution.runtime import gateway_for

                return gateway_for(cur, scope, message, default)
    if row is not None and not row["id"]:
        raise Blocked("model_disabled")
    try:
        if row is not None:
            gateway, _ = connection(expand(row), scope)
        else:
            gateway, _ = releases.connection(personal, scope)
    except Rejected:
        raise Blocked("configuration_changed") from None
    gateway.audit = getattr(default, "audit", None)
    return gateway

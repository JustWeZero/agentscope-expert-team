"""Immutable personal model configurations and single-attempt verification."""

import asyncio
import re
from typing import Annotated
from uuid import uuid4

import httpx
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import Field, SecretStr, field_validator, model_validator

from app.access import Personal, allowed, audit
from app.credentials import CredentialUnavailable, seal, unseal
from app.identity import Rejected
from app.models.broker import PATHS, Connection
from app.models.network import targets
from app.models.protocol import verify
from contracts.models import Blocked, ModelProtocol
from contracts.tasks import Effort, Version, Wire


class Discovery(Wire):
    provider: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    credential: SecretStr

    @field_validator("credential")
    @classmethod
    def valid_secret(cls, value):
        if not re.fullmatch(r"[!-~]{12,4096}", value.get_secret_value()):
            raise ValueError("invalid credential")
        return value


class Draft(Discovery):
    model: str = Field(min_length=1, max_length=200)
    protocol: ModelProtocol
    stream: bool = True
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    max_output_tokens: Version | None = None
    effort: Effort = "default"
    context_limit: int = Field(ge=2048, le=10_000_000)

    @model_validator(mode="after")
    def validate_options(self):
        if (
            (self.provider == "deepseek" and self.protocol != "chat")
            or self.model.strip() != self.model
            or not self.model.isprintable()
            or self.credential.get_secret_value() in self.model
            or (self.max_output_tokens or 0) > self.context_limit
        ):
            raise ValueError("invalid model configuration")
        return self


class Revision(Wire):
    version: Version


def require_personal(db, user):
    scope = user.scope
    if not allowed(user, "edit", Personal(scope.org_id, scope.principal_id, "model")):
        raise Rejected(403, "personal_only", "请先切换到本人的个人空间。")
    db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope.scope_id),))


def provider(name, base=None):
    item = targets().get(name)
    if item is None or base is not None and item.base != base:
        raise Rejected(
            409, "provider_unavailable", "接入目标未配置或已变更，请联系部署方。"
        )
    return item


def same_scope(user, scope):
    if user.scope != scope:
        raise Rejected(403, "forbidden", "当前空间已变更，请刷新页面。")


def discover(body: Discovery, recheck):
    try:
        return {
            "models": asyncio.run(
                provider(body.provider).discover(body.credential, recheck)
            )
        }
    except (OSError, Blocked, httpx.HTTPError):
        raise Rejected(
            502,
            "discovery_failed",
            "无法读取模型列表，请检查凭据和服务，或直接输入模型名称。",
        ) from None


def public(row):
    fields = (
        "provider",
        "model",
        "protocol",
        "stream",
        "temperature",
        "max_output_tokens",
        "effort",
        "context_limit",
        "version",
        "status",
        "reason",
    )
    result = {name: row[name] for name in fields}
    if row.get("overdue"):
        result.update(
            status="unknown",
            reason="验证未返回结果。请先核对服务端记录，系统不会自动重试。",
        )
    report = row.get("report") or {}
    target = targets().get(row["provider"]) if report.get("images") is True else None
    result["supports_images"] = bool(
        target and target.base == row["base"] and row["model"] in target.image_models
        and row["status"] in ("verified", "published")
    )
    return {"id": str(row["id"]), **result}


_READ = """SELECT *,status='verifying' AND verification_started <
           clock_timestamp()-interval '180 seconds' AS overdue FROM model_release"""


def catalog(db):
    with db.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(_READ + " ORDER BY id DESC").fetchall()
    return {
        "providers": [dict(id=p.id, label=p.label) for p in targets().values()],
        "models": [public(row) for row in rows],
    }


def lookup(db, key, version=None, *, lock=False):
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            _READ + " WHERE id=%s" + (" FOR UPDATE" if lock else ""), (key,)
        ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此模型，请检查当前空间。")
    if version is not None and version != row["version"]:
        raise Rejected(409, "version_changed", "模型版本不匹配，请刷新列表。")
    return row


def binding(row):
    return f"model:{row['scope_id']}:{row['route_ref']}:{row['credential_version']}:{row['base']}"


def create(db, user, draft: Draft):
    target = provider(draft.provider)
    scope = user.scope.scope_id
    fields = draft.model_dump(exclude={"credential"})
    fields.update(
        scope_id=scope, base=target.base, route_ref=uuid4(), credential_version=uuid4()
    )
    try:
        fields["sealed"] = seal(draft.credential.get_secret_value(), binding(fields))
    except CredentialUnavailable:
        raise Rejected(
            503, "credential_unavailable", "请部署方配置凭据加密密钥。"
        ) from None
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (f"model:{scope}:{draft.provider}:{draft.model}",),
    )
    with db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """INSERT INTO model_release(scope_id,provider,model,protocol,stream,temperature,
                max_output_tokens,effort,context_limit,base,route_ref,credential_version,sealed,version)
               SELECT %(scope_id)s,%(provider)s::text,%(model)s::text,%(protocol)s,%(stream)s,%(temperature)s,
                      %(max_output_tokens)s,%(effort)s,%(context_limit)s,%(base)s,%(route_ref)s,
                      %(credential_version)s,%(sealed)s,coalesce(max(version),0)+1
               FROM model_release WHERE scope_id=%(scope_id)s AND provider=%(provider)s::text AND model=%(model)s::text
               RETURNING *""",
            fields,
        ).fetchone()
    audit(db, user, "api", "model.create", True, row["id"], row["version"])
    return public(row)


def connection(row, scope):
    if row["scope_id"] != scope.scope_id:
        raise Blocked("forbidden")
    return open_gateway(row, scope, row["sealed"], binding(row))


def open_gateway(row, scope, sealed, context):
    target = provider(row["provider"], row["base"])
    route = Connection(
        scope,
        row["route_ref"],
        target.id,
        row["model"],
        "live",
        target.base + PATHS[row["protocol"]],
        row["credential_version"],
        row["stream"],
        row["stream"] and row["protocol"] == "chat",
        row["protocol"],
        row["temperature"],
        row["max_output_tokens"],
        row["effort"],
        supports_images=(
            row["model"] in target.image_models
            and (row["status"] == "draft" or (row.get("report") or {}).get("images") is True)
        ),
    )
    try:
        secret = SecretStr(unseal(sealed, context))
    except CredentialUnavailable:
        raise Blocked("credential_unavailable") from None
    return target.gateway(route, secret), route


def published(db, scope, key, version):
    row = lookup(db, key, version)
    if row["status"] != "published":
        raise Blocked("model_disabled")
    return connection(row, scope)


def next_status(row, operation):
    status = public(row)["status"]
    if operation == "publish" and status == "verified":
        provider(row["provider"], row["base"])
        new = "published"
    elif operation == "disable" and status not in ("disabled", "verifying"):
        new = "disabled"
    else:
        raise Rejected(
            409, "invalid_state", "当前版本无法执行此操作，请刷新并核对验证状态。"
        )
    return new


def change(db, user, key, version, operation):
    row = lookup(db, key, version, lock=True)
    new = next_status(row, operation)
    db.execute("UPDATE model_release SET status=%s,reason=NULL WHERE id=%s", (new, key))
    audit(db, user, "api", "model." + operation, True, key, version)
    return public(lookup(db, key))


def check_connection(session, key, version, *, shared=False):
    from app.catalog import space_models

    read = space_models.lookup if shared else lookup
    view = space_models.public if shared else public
    table = "space_release" if shared else "model_release"
    kind = "space_model." if shared else "model."
    with session() as (db, user):
        row = read(db, key, version, lock=True)
        if row["status"] != "draft":
            raise Rejected(
                409, "invalid_state", "此版本已经验证或正在验证，请刷新列表。"
            )
        owner = user.scope
        provider(row["provider"], row["base"])
        db.execute(
            f"""UPDATE {table} SET status='verifying',verification_started=clock_timestamp()
                      WHERE id=%s""",
            (key,),
        )
        audit(db, user, "api", kind + "verify", True, key, version)
        if shared:
            row["sealed"] = space_models.secret(db, key)

    def recheck():
        with session() as (db, actor):
            if actor.scope != owner or read(db, key, version)["status"] != "verifying":
                raise Blocked("forbidden")
            provider(row["provider"], row["base"])

    report = reason = None
    try:
        gateway, route = (space_models.connection if shared else connection)(row, owner)
        result = asyncio.run(
            verify(gateway, route, recheck=recheck, context_limit=row["context_limit"])
        )
        fields = ("request_ids", "provider_request_ids", "generation_ids", "first_ms")
        proof = {k: result[k] for k in fields}
        if route.supports_images:
            proof["images"] = True
        report = Jsonb(proof)
        status = "verified"
    except Blocked as exc:
        if exc.code in {"timeout", "transport_unknown", "upstream_unknown"}:
            status = "unknown"
            reason = "服务响应未确认，请核对供应商记录。系统不会自动重试。"
        else:
            status = "failed"
            reason = "验证未通过，请检查凭据、模型协议和工具调用能力后新建版本。"
            if exc.code in {"authentication", "forbidden"}:
                reason = "模型服务拒绝访问，请检查凭据和模型访问权限。"
            elif exc.code == "configuration_changed":
                reason = (
                    "连接或上下文窗口与服务不一致，请核对部署配置、凭据和 Token 上限。"
                )
    with session() as (db, actor):
        current = read(db, key, version, lock=True)
        if (
            actor.scope != owner
            or current["status"] != "verifying"
            or current["overdue"]
        ):
            raise Rejected(
                409, "verification_changed", "验证已失效，请刷新列表核对状态。"
            )
        db.execute(
            f"UPDATE {table} SET status=%s,reason=%s,report=%s WHERE id=%s",
            (status, reason, report, key),
        )
        audit(db, actor, "api", kind + status, True, key, version)
        return view(read(db, key))

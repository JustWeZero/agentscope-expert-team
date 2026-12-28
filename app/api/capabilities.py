"""Workspace capability previews, publication and owner-managed lifecycle."""

from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import Field, model_validator

from app.api import skill_imports
from app.credentials import CredentialUnavailable
from app.gateway import variables
from app.gateway.mcp.transport import MCPUnavailable, registered, session, tools
from app.identity import Rejected
from app.sandbox import variables as vault
from app.skills.packages import PACK_BYTES, Load, Manifest, Tool
from app.tools import capabilities
from contracts.tasks import Id, Version, Wire
from contracts.tools import Key
from contracts.tools.mcp import Fingerprint, ToolSpec, payload


class Remote(Wire):
    endpoint: str = Field(max_length=1024)
    credential_variable: str | None = Field(default=None, pattern=vault.NAME)
    bearer_token: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9._~+/-]+=*$", max_length=4096, repr=False, exclude=True,
    )

    @model_validator(mode="after")
    def single_credential(self):
        if self.bearer_token and self.credential_variable:
            raise ValueError("choose one bearer source")
        return self

    def credential(self, db, scope, host):
        if self.credential_variable:
            return variables.for_mcp(db, scope, self.credential_variable, host, importing=True)
        return self.bearer_token, None, None


class Selection(Wire):
    name: Key
    load: Load = "lazy"
    fields: list[Key] = Field(default_factory=list, max_length=16)


class ImportRemote(Remote):
    name: str = Field(min_length=1, max_length=60)
    fingerprint: Fingerprint
    selected: list[Selection] = Field(min_length=1, max_length=32)


class Revision(Wire):
    revision: Version


class Toggle(Revision):
    enabled: bool


@dataclass(frozen=True)
class Discovery:
    host: str
    tools: dict[str, ToolSpec]
    checksum: str


async def _remote(endpoint: str, host: str, token: str | None) -> Discovery:
    async with session(endpoint, token) as peer:
        known = await tools(peer)
    if not known:
        raise Rejected(422, "no_tools", "此服务没有可用的只读工具。")
    data = payload([known[name].model_dump() for name in sorted(known)], PACK_BYTES)
    if token and token.encode() in data:
        raise MCPUnavailable
    return Discovery(host, known, sha256(data).hexdigest())


def _manifest(body: ImportRemote, discovery: Discovery) -> Manifest:
    if discovery.checksum != body.fingerprint:
        raise Rejected(409, "source_changed", "MCP 定义已变化，请重新预览。")
    try:
        variable = "MCP_" + uuid4().hex.upper() if body.bearer_token else body.credential_variable
        manifest = Manifest(
            name=body.name, endpoint=body.endpoint, credential_variable=variable,
            tools=tuple(Tool(spec=discovery.tools[item.name], load=item.load, fields=tuple(item.fields))
                        for item in body.selected),
        )
        if body.bearer_token and body.bearer_token in manifest.model_dump_json():
            raise ValueError
        return manifest
    except (KeyError, ValueError):
        raise Rejected(422, "invalid_package", "请核对所选工具及结果字段。") from None


def routes(connect, authenticate) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings/capabilities")

    @contextmanager
    def principal(request):
        try:
            with connect() as db, db.transaction():
                user = authenticate(db, request)
                db.execute("SELECT set_config('app.scope_id',%s,true)", (str(user.scope.scope_id),))
                yield db, user
        except CredentialUnavailable:
            raise Rejected(503, "credential_unavailable", "变量凭据暂不可用。") from None
        except variables.VariableDenied:
            raise Rejected(422, "variable_unavailable", "请检查当前空间的凭据变量及目标主机授权。") from None

    @contextmanager
    def account(request):
        with principal(request) as (db, user):
            yield db, user.scope

    @asynccontextmanager
    async def inspect(request, body, *, expected_scope=None):
        try:
            with account(request) as (db, scope):
                if expected_scope and scope != expected_scope:
                    raise Rejected(409, "source_changed", "当前工作空间已变化，请重新预览。")
                host = registered(body.endpoint).host
                credential = body.credential(db, scope, host)
            discovery = await _remote(body.endpoint, host, credential[0])
        except (MCPUnavailable, ValueError):
            raise Rejected(422, "mcp_unavailable", "无法读取 MCP 工具，请检查已登记的地址和鉴权配置。") from None
        with principal(request) as (db, user):
            if user.scope != scope or credential != body.credential(db, scope, host):
                raise Rejected(409, "source_changed", "工作空间或凭据已变化，请重新预览。")
            yield db, user, discovery

    @router.get("")
    def packages(request: Request):
        with account(request) as (db, scope):
            return {"packages": capabilities.inventory(db, scope)}

    @router.post("/preview/remote")
    async def preview_remote(body: Remote, request: Request):
        async with inspect(request, body) as (_, _, discovery):
            return {"tools": [spec.model_dump() for spec in discovery.tools.values()], "fingerprint": discovery.checksum}

    async def save(request, body, *, package_id=None, revision=None):
        async with inspect(request, body) as (db, user, discovery):
            manifest = _manifest(body, discovery)
            if body.bearer_token:
                vault.bind(db, user.scope)
                grant = vault.HostGrant(user.scope.workspace_id, discovery.host)
                vault.create(db, user, manifest.credential_variable, body.bearer_token, (grant,), preset=False)
            if package_id is None:
                return capabilities.install(db, user.scope, manifest)
            return capabilities.refresh(db, user.scope, package_id, revision, manifest)

    @router.post("/remote", status_code=201)
    async def install_remote(body: ImportRemote, request: Request):
        return await save(request, body)

    @router.put("/{package_id}/remote")
    async def refresh_remote(package_id: Id, revision: int, body: ImportRemote, request: Request):
        return await save(request, body, package_id=int(package_id), revision=revision)

    @router.post("/{package_id}/publish")
    async def publish(package_id: Id, body: Revision, request: Request):
        key = int(package_id), body.revision
        with account(request) as (db, scope):
            draft = capabilities.pending_remote(db, scope, *key)
            if not draft:
                return capabilities.publish(db, scope, *key)
        remote = Remote(endpoint=draft.endpoint, credential_variable=draft.credential_variable)
        async with inspect(request, remote, expected_scope=scope) as (db, user, discovery):
            if any(discovery.tools.get(tool.spec.name) != tool.spec for tool in draft.tools):
                raise Rejected(409, "source_changed", "远端工具已变化，请先刷新能力包。")
            return capabilities.publish(db, user.scope, *key)

    @router.patch("/{package_id}")
    def toggle(package_id: Id, body: Toggle, request: Request):
        with account(request) as (db, scope):
            return capabilities.enable(db, scope, int(package_id), body.revision, body.enabled)

    @router.delete("/{package_id}", status_code=204)
    def remove(package_id: Id, revision: int, request: Request):
        with account(request) as (db, scope):
            capabilities.remove(db, scope, int(package_id), revision)

    router.include_router(skill_imports.routes(account))
    return router

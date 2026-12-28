"""Workspace capability previews, publication and owner-managed lifecycle."""

from contextlib import contextmanager
from hashlib import sha256

from fastapi import APIRouter, Request
from pydantic import Field, ValidationError

from app.api import skill_imports
from app.gateway.mcp.transport import MCPUnavailable, session, tools
from app.identity import Rejected
from app.skills.packages import PACK_BYTES, Load, Manifest, Tool, load_package
from app.tools import capabilities
from contracts.tasks import Id, Version, Wire
from contracts.tools import Key
from contracts.tools.mcp import Fingerprint, payload


class Bundle(Wire):
    content: str = Field(max_length=(PACK_BYTES + 2) // 3 * 4, repr=False)


class ImportBundle(Bundle):
    fingerprint: Fingerprint


class Remote(Wire):
    endpoint: str = Field(max_length=1024)


class Selection(Wire):
    name: Key
    load: Load = "lazy"
    fields: list[Key] = Field(default_factory=list, max_length=16)


class ImportRemote(Remote):
    name: str = Field(min_length=1, max_length=60)
    fingerprint: Fingerprint
    credential_variable: str | None = Field(default=None)
    selected: list[Selection] = Field(min_length=1, max_length=32)


class Revision(Wire):
    revision: Version


class Toggle(Revision):
    enabled: bool


def _bundle(body: Bundle) -> tuple[Manifest, str]:
    try:
        return load_package(body.content)
    except (ValueError, ValidationError, RecursionError):
        raise Rejected(422, "invalid_package", "无法验证离线能力包。") from None


async def _remote(body: Remote):
    try:
        async with session(body.endpoint) as peer:
            known = await tools(peer)
        if not known:
            raise Rejected(422, "no_tools", "此服务没有可用的只读工具。")
        checksum = sha256(payload(
            [known[name].model_dump() for name in sorted(known)], PACK_BYTES,
        )).hexdigest()
        return known, checksum
    except (MCPUnavailable, ValueError, ValidationError):
        raise Rejected(422, "mcp_unavailable", "无法读取已登记的 MCP 服务。") from None


async def _manifest(body: ImportRemote) -> Manifest:
    known, checksum = await _remote(body)
    if checksum != body.fingerprint:
        raise Rejected(409, "source_changed", "MCP 定义已变化，请重新预览。")
    try:
        return Manifest(
            name=body.name, endpoint=body.endpoint, credential_variable=body.credential_variable,
            tools=tuple(Tool(spec=known[item.name], load=item.load, fields=tuple(item.fields))
                        for item in body.selected),
        )
    except (KeyError, ValueError, ValidationError):
        raise Rejected(422, "invalid_package", "请核对所选工具及结果字段。") from None


def routes(connect, authenticate) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings/capabilities")

    @contextmanager
    def account(request):
        with connect() as db, db.transaction():
            scope = authenticate(db, request).scope
            db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope.scope_id),))
            yield db, scope

    @router.get("")
    def packages(request: Request):
        with account(request) as (db, scope):
            return {"packages": capabilities.inventory(db, scope)}

    @router.post("/preview/bundle")
    def preview_bundle(body: Bundle, request: Request):
        with account(request):
            manifest, checksum = _bundle(body)
            return manifest.metadata() | {"fingerprint": checksum}

    @router.post("/preview/remote")
    async def preview_remote(body: Remote, request: Request):
        with account(request):
            pass
        known, checksum = await _remote(body)
        return {"tools": [spec.model_dump() for spec in known.values()], "fingerprint": checksum}

    @router.post("/bundle", status_code=201)
    def install_bundle(body: ImportBundle, request: Request):
        with account(request) as (db, scope):
            manifest, checksum = _bundle(body)
            if checksum != body.fingerprint:
                raise Rejected(409, "source_changed", "离线包已变化，请重新预览。")
            return capabilities.install(db, scope, manifest)

    @router.post("/remote", status_code=201)
    async def install_remote(body: ImportRemote, request: Request):
        with account(request):
            pass
        manifest = await _manifest(body)
        with account(request) as (db, scope):
            return capabilities.install(db, scope, manifest)

    @router.put("/{package_id}/bundle")
    def refresh_bundle(package_id: Id, revision: int, body: ImportBundle, request: Request):
        with account(request) as (db, scope):
            manifest, checksum = _bundle(body)
            if checksum != body.fingerprint:
                raise Rejected(409, "source_changed", "离线包已变化，请重新预览。")
            return capabilities.refresh(db, scope, int(package_id), revision, manifest)

    @router.put("/{package_id}/remote")
    async def refresh_remote(package_id: Id, revision: int, body: ImportRemote, request: Request):
        with account(request):
            pass
        manifest = await _manifest(body)
        with account(request) as (db, scope):
            return capabilities.refresh(db, scope, int(package_id), revision, manifest)

    @router.post("/{package_id}/publish")
    def publish(package_id: Id, body: Revision, request: Request):
        with account(request) as (db, scope):
            return capabilities.publish(db, scope, int(package_id), body.revision)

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

import json
from contextlib import contextmanager
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from app.access import audit
from app.api.agents import CommandKey, ReleaseVersion, expected
from app.catalog.agents import draft_etag
from app.catalog.shared import require as require_workspace
from app.connectors import security
from app.connectors.a2a import catalog as a2a
from app.identity import Rejected
from contracts.tasks import Id, Wire

from . import editor, inspect_peer, validate_binding
from .discovery import Configuration, Named, Trial, problems, trial_result, trial_tool


def signature(request, body):
    if len(request.headers.getlist("idempotency-key")) != 1:
        raise Rejected(422, "invalid_input", "请只传一个消息键。")
    data = body.model_dump() if body else None
    if isinstance(body, Configuration) and body.token is not None:
        data["token"] = body.token.get_secret_value()
    parts = [request.method, request.url.path, request.headers.getlist("if-match"), data]
    return sha256(json.dumps(parts, sort_keys=True).encode()).digest()


def replay(db, sid, nonce, digest):
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (f"mcp:{sid}:{nonce.hex()}",))
    saved = db.execute(
        "SELECT request_hash,response FROM mcp_receipt WHERE scope_id=%s AND key_hash=%s",
        (sid, nonce),
    ).fetchone()
    if saved:
        if saved[0] != digest:
            raise Rejected(409, "idempotency_conflict", "消息键已用于其他操作。")
        if saved[1].get("pending"):
            raise Rejected(409, "trial_pending", "已发送试跑，请勿重复提交。")
        return saved[1]


def remember(db, sid, nonce, digest, result):
    db.execute("INSERT INTO mcp_receipt VALUES(%s,%s,%s,%s)", (sid, nonce, digest, Jsonb(result)))


def tagged(response, result):
    if "revision" in result:
        response.headers["ETag"] = draft_etag(result["id"], result["revision"])
    return result


def routes(connect, authenticate, *, shared=False):
    router = APIRouter(prefix="/api/v1/" + ("workspace/" if shared else "") + "agent-connections")

    @contextmanager
    def session(request, scope=None, *, manage=True):
        try:
            with connect() as db, db.transaction():
                user = authenticate(db, request)
                if scope and user.scope != scope:
                    raise Rejected(403, "forbidden", "当前账号或工作空间已变更。")
                if shared:
                    require_workspace(db, user, manage)
                else:
                    db.execute("SELECT set_config('app.scope_id',%s,true)", (str(user.scope.scope_id),))
                yield db, user
        except UniqueViolation:
            raise Rejected(409, "name_conflict", "连接名称已存在，请换一个名称。") from None

    def mutate(request, key, op, cid=None, body=None, version=None, *, scope=None, snapshot=None):
        nonce, digest = sha256(key.encode()).digest(), signature(request, body)
        with session(request, scope) as (db, user):
            scope = user.scope
            cached = replay(db, scope.scope_id, nonce, digest)
            if cached:
                return cached
            if op == "create":
                config = editor.configure(db, scope, body, shared=shared)
                result_id = editor.insert(db, scope, body.name, config, shared=shared)
            else:
                row = editor.load(db, scope, cid, expected(request), shared=shared)
                result_id = editor.change(db, scope, row, op, body, version, snapshot)
            result = editor.view(db, scope, result_id, shared=shared) if result_id else {"deleted": True}
            if op == "publish" and row["draft"].get("protocol") == "a2a":
                release = editor.version_row(db, cid, result["versions"][0]["version"], shared=shared)
                a2a.publish_workers(db, user, release)
                result = editor.view(db, scope, result_id, shared=shared)
            remember(db, scope.scope_id, nonce, digest, result)
            audit(db, user, "api", "mcp." + op, True, int(result_id or cid),
                  result["versions"][0]["version"] if op == "publish" else version or result.get("revision"))
            return result

    async def contact(request, key, op, cid, body):
        nonce, digest = sha256(key.encode()).digest(), signature(request, body)
        tag = expected(request)
        with session(request) as (db, user):
            scope = user.scope
            sid = scope.scope_id
            cached = replay(db, sid, nonce, digest)
            if cached:
                return cached
            row = editor.load(db, scope, cid, tag, shared=shared)
            draft, report = row["draft"], row["report"]
            public_card = op == "detect" and draft.get("protocol") == "a2a"
            if not draft["credential_id"] and not public_card:
                raise Rejected(409, "binding_required", "请先为此连接绑定服务凭据。")
            if op != "detect":
                if not report or not report["current"] or problems(draft, report["snapshot"]):
                    raise Rejected(409, "mcp_changed", "请先检测当前配置并修正能力声明。")
                validate_binding(db, scope, draft, report["snapshot"], shared=shared)
            if op == "trial" and draft.get("protocol") == "a2a":
                raise Rejected(409, "trial_denied", "请从已授权的专家定义试跑。")
            if op == "trial":
                tool = trial_tool(report["snapshot"], draft, body)

        def authorize():
            with session(request, scope) as (db, user):
                if replay(db, sid, nonce, digest):
                    raise Rejected(409, "trial_finished", "试跑已完成，请查看原结果。")
                editor.load(db, scope, cid, tag, shared=shared)
                validate_binding(db, scope, draft, snapshot, shared=shared)
                remember(db, sid, nonce, digest, {"pending": True})
                db.execute("UPDATE mcp_connection SET tried=true WHERE id=%s", (int(cid),))
                audit(db, user, "api", "mcp.trial", True, int(cid), row["revision"])

        try:
            if draft.get("protocol") == "a2a":
                card = await a2a.discover(a2a.CardRequest(card_url=draft["card_url"], binding=draft["binding"]))
                snapshot = a2a.snapshot(draft, card)
                if op == "publish" and snapshot != report["snapshot"]:
                    raise Rejected(409, "mcp_changed", "卡片已变化，请重新检测。")
                return mutate(request, key, op, cid, body, scope=scope, snapshot=snapshot)
            with connect() as db:
                async with security.session(
                    db, scope, draft["endpoint"], draft["credential_id"], draft["credential_version"],
                    timeout=draft["timeout"], shared=shared,
                ) as peer:
                    snapshot = await inspect_peer(peer)
                    if op != "detect" and snapshot != report["snapshot"]:
                        raise Rejected(409, "mcp_changed", "服务身份或工具定义已变化，请重新检测并核对差异。")
                    if op == "trial":
                        reply = await peer.call_tool(body.tool, body.arguments, authorize=authorize)
        except Rejected as exc:
            if exc.code in ("mcp_changed", "invalid_tool", "missing_subject") or op == "detect":
                with session(request, scope) as (db, _):
                    db.execute(
                        """UPDATE mcp_connection SET report=jsonb_set(report,'{current}','false'),revision=revision+1
                           WHERE id=%s AND revision=%s AND report IS NOT NULL""",
                        (int(cid), row["revision"]),
                    )
            raise
        if op == "trial":
            result = {"result": trial_result(tool, reply)}
            with session(request, scope) as (db, _):
                db.execute(
                    "UPDATE mcp_receipt SET response=%s WHERE (scope_id,key_hash)=(%s,%s)",
                    (Jsonb(result), sid, nonce),
                )
            return result
        return mutate(request, key, op, cid, body, scope=scope, snapshot=snapshot)

    @router.post("/card")
    async def card(request: Request, body: a2a.CardRequest):
        with session(request) as (_, user):
            scope = user.scope
        result = await a2a.discover(body)
        with session(request, scope):
            pass
        return result | {"skills": [dict(**item, id=key, tool=a2a.local_key(key))
                                    for key, item in result["skills"].items()]}

    @router.get("")
    def listing(request: Request, q: str = Query("", max_length=80),
                kind: Literal["mcp", "a2a"] | None = None,
                status: Literal["draft", "published", "disabled"] | None = None):
        with session(request, manage=False) as (db, user):
            if shared and not user.spaces[user.scope.workspace_id].is_admin:
                return editor.published(db, user.scope, q, status, kind=kind)
            return editor.catalog(db, user.scope, q, status, shared=shared, kind=kind)

    @router.post("", status_code=201)
    def create(request: Request, response: Response, key: CommandKey, body: Configuration):
        return tagged(response, mutate(request, key, "create", body=body))

    @router.get("/{cid}/draft")
    def draft(request: Request, response: Response, cid: Id):
        with session(request) as (db, user):
            return tagged(response, editor.view(db, user.scope, cid, shared=shared))

    @router.put("/{cid}/draft")
    def save(request: Request, response: Response, key: CommandKey, cid: Id, body: Configuration):
        return tagged(response, mutate(request, key, "save", cid, body))

    @router.post("/{cid}/detect")
    async def detect(request: Request, response: Response, key: CommandKey, cid: Id, body: Wire):
        return tagged(response, await contact(request, key, "detect", cid, body))

    @router.post("/{cid}/trial")
    async def trial(request: Request, key: CommandKey, cid: Id, body: Trial):
        return await contact(request, key, "trial", cid, body)

    @router.post("/{cid}/publish")
    async def publish(request: Request, response: Response, key: CommandKey, cid: Id, body: Named):
        return tagged(response, await contact(request, key, "publish", cid, body))

    @router.post("/{cid}/copy", status_code=201)
    def duplicate(request: Request, response: Response, key: CommandKey, cid: Id, body: Named):
        return tagged(response, mutate(request, key, "copy", cid, body))

    @router.get("/{cid}/versions/{version}")
    def detail(request: Request, cid: Id, version: ReleaseVersion):
        with session(request, manage=False) as (db, user):
            if shared and not user.spaces[user.scope.workspace_id].is_admin:
                return editor.member_view(editor.version_row(db, cid, version, shared=True))
            return editor.detail(db, cid, version, shared=shared)

    @router.get("/{cid}/versions/{version}/impact")
    def impact(request: Request, cid: Id, version: ReleaseVersion):
        with session(request) as (db, _):
            editor.version_row(db, cid, version, shared=shared)
            return editor.impact(db, cid, version, shared=shared)

    @router.post("/{cid}/versions/{version}/restore")
    def restore(request: Request, response: Response, key: CommandKey, cid: Id, version: ReleaseVersion, body: Wire):
        return tagged(response, mutate(request, key, "restore", cid, body, version))

    @router.post("/{cid}/versions/{version}/disable")
    def disable(request: Request, response: Response, key: CommandKey, cid: Id, version: ReleaseVersion, body: Wire):
        return tagged(response, mutate(request, key, "disable", cid, body, version))

    @router.delete("/{cid}")
    def delete(request: Request, key: CommandKey, cid: Id):
        return mutate(request, key, "delete", cid)

    return router

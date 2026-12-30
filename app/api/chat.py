"""Formal runs use current credentials and an immutable published target."""

from contextlib import contextmanager

from fastapi import APIRouter, Request

from app import conversations, goals
from app.conversations import files
from app.identity import Rejected
from app.storage import scoped
from contracts.tasks import Preview


@contextmanager
def identity(connect, user):
    with connect() as auth, auth.transaction():
        auth.execute(
            "SELECT set_config('app.scope_id',%s,true)", (str(user.scope.scope_id),)
        )
        yield auth


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/chat")

    def member(request):
        if request.query_params:
            raise Rejected(422, "invalid_input", "请检查查询参数。")
        with connect() as db:
            return current_identity(db, request)

    @router.get("/targets")
    def targets(request: Request):
        from app.catalog import shared

        user = member(request)
        with identity(connect, user) as auth:
            items = conversations.targets(auth, user)
            return {
                "items": items,
                "default_unavailable": shared.unavailable_default(auth, user, items),
            }

    @router.post("/preview")
    def preview(request: Request, body: Preview):
        user = member(request)
        with (
            connect("TASK_DATABASE_URL") as db,
            scoped(db, user.scope),
            identity(connect, user) as auth,
        ):
            source = None
            if body.source:
                mode, source, _ = goals.review_source(
                    db, user.scope.scope_id, body.conversation_id, body.source
                )
                if body.mode != mode or not body.instance or body.instance.mode != "new":
                    raise goals.changed()
            result = conversations.preview(db, auth, user, body, source=source)
            may_write = result["writable"] or any(
                "MCP · " in target for target in result["permissions"]["external_targets"]
            )
            result["verification_notice"] = (
                "若写入服务不支持按原操作号核实，断线后无法确认结果。请勿重复提交。"
                if may_write and not body.read_only else None
            )
            writes = [cap for cap in result.get("delegated", ()) if not cap["read_only"]]
            if writes and set(result["writable"]) == {cap["tool"] for cap in writes}:
                result["verification_notice"] = (
                    "若写入中断，请按原操作号核实。请勿重复提交。"
                    if all("query" in cap["actions"] for cap in writes) else
                    "有工具不支持按原号核实。请核对下方各工具的限制，断线后请勿重复提交。"
                )
            if result.get("capability") and may_write:
                result["verification_notice"] = (
                    "若中断，请按原操作号核实。请勿重复提交。"
                    if "query" in result["capability"]["actions"] else
                    "此服务仅支持提交，断线后无法按原操作号核实。请勿重复提交。"
                )
            return result

    @router.post("/attachments", status_code=201)
    def upload(request: Request, body: files.Upload):
        user = member(request)
        with identity(connect, user) as auth:
            target = conversations.resolve(auth, user, body)
        raw = files.validate(body, target["images"])
        storage, key, digest = files.put(raw)
        try:
            with connect("TASK_DATABASE_URL") as db, scoped(db, user.scope):
                uploaded = files.register(
                    db, user.scope.scope_id, body, key, digest, len(raw)
                )
                expired = files.pending_disposal(db, user.scope.scope_id)
        except Exception:
            files.discard(storage, key)
            raise
        files.collect(connect, user.scope, expired)
        return uploaded

    return router

"""Formal runs use current credentials and an immutable published target."""

from contextlib import contextmanager

from fastapi import APIRouter, Request

from app import conversations
from app.conversations import files
from app.identity import Rejected
from app.storage import scoped
from contracts.tasks import Selection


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
    def preview(request: Request, body: Selection):
        user = member(request)
        with (
            connect("TASK_DATABASE_URL") as db,
            scoped(db, user.scope),
            identity(connect, user) as auth,
        ):
            return conversations.preview(db, auth, user, body)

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

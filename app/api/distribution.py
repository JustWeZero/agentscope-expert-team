"""Versioned organization grants and workspace-local restrictions."""

from contextlib import contextmanager

from fastapi import APIRouter, Request

from app.api.agents import CommandKey
from app.catalog import distribution
from app.identity import Rejected
from contracts.tasks import Id


def routes(connect, require_session) -> APIRouter:
    router = APIRouter(prefix="/api/v1/presets")

    @contextmanager
    def session(request):
        with connect() as db, db.transaction():
            user = require_session(db, request)
            db.execute(
                "SELECT set_config('app.scope_id',%s,true)", (str(user.scope.scope_id),)
            )
            yield db, user

    @router.get("")
    def catalog(request: Request):
        with session(request) as (db, user):
            return distribution.catalog(db, user)

    @router.post("/preview")
    def preview(request: Request, body: distribution.Selection):
        with session(request) as (db, user):
            return distribution.preview(db, user, body)

    @router.post("/apply")
    def apply(request: Request, body: distribution.Apply):
        with session(request) as (db, user):
            return distribution.apply(db, user, body)

    @router.post("/{grant_id}/revoke")
    def revoke(request: Request, grant_id: Id):
        with session(request) as (db, user):
            return distribution.revoke(db, user, int(grant_id))

    @router.post("/{grant_id}/restrict")
    def restrict(request: Request, grant_id: Id, body: distribution.Restriction):
        with session(request) as (db, user):
            return distribution.restrict(db, user, int(grant_id), body.blocked)

    @router.post("/{resource_id}/copy", status_code=201)
    def copy(
        request: Request, resource_id: Id, body: distribution.Copy, key: CommandKey
    ):
        with session(request) as (db, user):
            if len(request.headers.getlist("idempotency-key")) != 1:
                raise Rejected(422, "invalid_input", "请只传一个消息键。")
            return distribution.copy(db, user, int(resource_id), body.version, key)

    return router

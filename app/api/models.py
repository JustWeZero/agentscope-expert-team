from contextlib import contextmanager

from fastapi import APIRouter, Request

from app.models import releases
from contracts.tasks import Id


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/models")

    @contextmanager
    def session(request):
        with connect() as db, db.transaction():
            user = current_identity(db, request)
            releases.require_personal(db, user)
            yield db, user

    @router.get("")
    def list_models(request: Request):
        with session(request) as (db, _):
            return releases.catalog(db)

    @router.post("/discover")
    def discover(body: releases.Discovery, request: Request):
        with session(request) as (_, user):
            scope = user.scope

        def recheck():
            with session(request) as (_, current):
                releases.same_scope(current, scope)

        result = releases.discover(body, recheck)
        recheck()
        return result

    @router.post("", status_code=201)
    def create(body: releases.Draft, request: Request):
        with session(request) as (db, user):
            return releases.create(db, user, body)

    @router.get("/{key}")
    def detail(key: Id, request: Request):
        with session(request) as (db, _):
            return releases.public(releases.lookup(db, int(key)))

    @router.post("/{key}/verify")
    def verify(key: Id, body: releases.Revision, request: Request):
        return releases.check_connection(
            lambda: session(request), int(key), body.version
        )

    @router.post("/{key}/publish")
    def publish(key: Id, body: releases.Revision, request: Request):
        with session(request) as (db, user):
            return releases.change(db, user, int(key), body.version, "publish")

    @router.post("/{key}/disable")
    def disable(key: Id, body: releases.Revision, request: Request):
        with session(request) as (db, user):
            return releases.change(db, user, int(key), body.version, "disable")

    return router

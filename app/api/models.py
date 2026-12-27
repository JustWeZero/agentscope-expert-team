from contextlib import contextmanager

from fastapi import APIRouter, Request

from app.catalog import space_models
from app.models import releases
from contracts.tasks import Id


def routes(connect, current_identity, *, shared=False):
    store = space_models if shared else releases
    router = APIRouter(prefix="/api/v1/space-models" if shared else "/api/v1/models")

    @contextmanager
    def session(request, *, manage=True):
        with connect() as db, db.transaction():
            user = current_identity(db, request)
            if shared:
                space_models.require(db, user, manage)
            else:
                releases.require_personal(db, user)
            yield db, user

    @router.get("")
    def list_models(request: Request):
        with session(request, manage=False) as (db, user):
            return space_models.catalog(db, user) if shared else releases.catalog(db)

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
            return store.create(db, user, body)

    @router.get("/{key}")
    def detail(key: Id, request: Request):
        with session(request, manage=False) as (db, _):
            return store.public(store.lookup(db, int(key)))

    @router.post("/{key}/verify")
    def verify(key: Id, body: releases.Revision, request: Request):
        return releases.check_connection(
            lambda: session(request), int(key), body.version, shared=shared
        )

    @router.post("/{key}/publish")
    def publish(key: Id, body: releases.Revision, request: Request):
        with session(request) as (db, user):
            return store.change(db, user, int(key), body.version, "publish")

    @router.post("/{key}/disable")
    def disable(key: Id, body: releases.Revision, request: Request):
        with session(request) as (db, user):
            return store.change(db, user, int(key), body.version, "disable")

    if shared:

        @router.get("/{key}/impact")
        def impact(key: Id, request: Request):
            with session(request) as (db, _):
                return space_models.impact(db, int(key))

        @router.post("/{key}/bind")
        def bind(key: Id, body: releases.Revision, request: Request):
            with session(request, manage=False) as (db, user):
                return space_models.bind(db, user, int(key), body.version)

    return router

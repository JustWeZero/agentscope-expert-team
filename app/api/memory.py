from typing import Annotated

from fastapi import APIRouter, Header, Query, Request

from app import memory
from contracts.tasks import Id, Key
from contracts.tools.native import Name

Limit = Annotated[int, Query(ge=1, le=50)]


def routes(task_session):
    router = APIRouter(prefix="/api/v1/tasks/{root_id}/memory")

    @router.get("/access")
    def access(request: Request, root_id: Id):
        with task_session(request) as (db, sid):
            return memory.authority(db, sid, int(root_id))

    @router.get("")
    def search(
        request: Request,
        root_id: Id,
        q: Annotated[str, Query(max_length=256)] = "",
        after: Name | None = None,
        limit: Limit = 20,
    ):
        with task_session(request, "q", "after", "limit") as (db, sid):
            rid = memory.require(db, sid, int(root_id), "read")
            return memory.search(db, sid, rid, q, after or "", limit)

    @router.post("")
    def save(
        request: Request,
        root_id: Id,
        body: memory.Save,
        key: Annotated[Key, Header(alias="Idempotency-Key")],
    ):
        with task_session(request) as (db, sid):
            return memory.save(db, sid, int(root_id), key, body)

    @router.get("/history")
    def history(
        request: Request, root_id: Id, before: Id | None = None, limit: Limit = 10
    ):
        with task_session(request, "before", "limit") as (db, sid):
            rid = memory.require(db, sid, int(root_id), "history")
            return memory.history(
                db, sid, int(root_id), rid, int(before) if before else None, limit
            )

    return router

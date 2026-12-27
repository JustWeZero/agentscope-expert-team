from typing import Annotated
from fastapi import APIRouter, Request, Header
from app.views import graph
from contracts.tasks import Id, Key


def routes(task_session):
    router = APIRouter(prefix="/api/v1/tasks/{root_id}/graph")

    @router.get("")
    def read(request: Request, root_id: Id):
        with task_session(request) as (db, sid):
            return graph.graph(db, sid, int(root_id))

    @router.post("/stop")
    def stop(
        request: Request,
        root_id: Id,
        body: graph.Stop,
        key: Annotated[Key, Header(alias="Idempotency-Key")],
    ):
        with task_session(request) as (db, sid):
            return graph.stop(db, sid, int(root_id), key, body)

    return router

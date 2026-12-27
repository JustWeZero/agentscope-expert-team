"""Historical reads have their own bounded cursor and no execution commands."""

from typing import Annotated

from fastapi import APIRouter, Query, Request

from app import history
from contracts.tasks import Counter, Id


def routes(task_session):
    router = APIRouter(prefix="/api/v1/tasks/{root_id}/replay")

    @router.get("")
    def timeline(
        request: Request,
        root_id: Id,
        upper: Counter | None = None,
        after: Counter = "0",
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ):
        with task_session(request, "upper", "after", "limit") as (db, sid):
            return history.timeline(
                db,
                sid,
                int(root_id),
                int(upper) if upper is not None else None,
                int(after),
                limit,
            )

    @router.get("/frame")
    def frame(request: Request, root_id: Id, upper: Counter, at: Counter):
        with task_session(request, "upper", "at") as (db, sid):
            return history.frame(db, sid, int(root_id), int(upper), int(at))

    return router

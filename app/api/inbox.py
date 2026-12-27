"""Task messages, separate from the inbox of execution questions."""

from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response

from app import inbox
from app.identity import Rejected
from contracts.tasks import Counter, Id, Key

PageSize = Annotated[int, Query(ge=1, le=100)]
CommandKey = Annotated[Key, Header(alias="Idempotency-Key")]


def routes(task_session):
    router = APIRouter(prefix="/api/v1")

    @router.get("/task-message-targets")
    def targets(request: Request, after: Counter = "0", limit: PageSize = 50):
        with task_session(request, "after", "limit") as (db, sid):
            return inbox.targets(db, sid, int(after), limit)

    @router.get("/task-messages")
    def messages(
        request: Request,
        root_id: Id | None = None,
        after: Counter = "0",
        limit: PageSize = 50,
    ):
        with task_session(request, "root_id", "after", "limit") as (db, sid):
            return inbox.messages(
                db, sid, int(root_id) if root_id else None, int(after), limit
            )

    @router.post("/task-messages/{delivery_id}/read")
    def read(request: Request, delivery_id: Id):
        with task_session(request) as (db, sid):
            return inbox.read(db, sid, int(delivery_id))

    @router.get("/tasks/{root_id}/message-subscriptions")
    def subscriptions(request: Request, root_id: Id):
        with task_session(request) as (db, sid):
            return inbox.subscriptions(db, sid, int(root_id))

    @router.put("/tasks/{root_id}/message-subscriptions")
    def subscribe(request: Request, root_id: Id, body: inbox.Subscribe):
        with task_session(request) as (db, sid):
            return inbox.subscribe(db, sid, int(root_id), body)

    @router.delete(
        "/tasks/{root_id}/message-subscriptions/{recipient_root_id}", status_code=204
    )
    def unsubscribe(request: Request, root_id: Id, recipient_root_id: Id):
        with task_session(request) as (db, sid):
            inbox.unsubscribe(db, sid, int(root_id), int(recipient_root_id))
        return Response(status_code=204)

    @router.post("/tasks/{root_id}/messages")
    def send(request: Request, root_id: Id, body: inbox.Send, key: CommandKey):
        if len(request.headers.getlist("idempotency-key")) != 1:
            raise Rejected(422, "invalid_input", "请只传一个消息键。")
        with task_session(request) as (db, sid):
            return inbox.send(db, sid, int(root_id), body, key)

    return router

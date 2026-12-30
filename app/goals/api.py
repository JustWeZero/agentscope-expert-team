"""Goal selection and reopening over the ordinary task authorization boundary."""

from typing import Annotated

from app.tasks.admission import accepting
from fastapi import APIRouter, Header, Request

from app import conversations, goals
from app.identity import Rejected
from app.tasks import commands
from contracts.tasks import Id, Key, Receipt, Reopen


def routes(task_session, connect):
    router = APIRouter(prefix="/api/v1/tasks/{root_id}")

    @router.get("/goal")
    def detail(request: Request, root_id: Id):
        with task_session(request) as (db, sid):
            return goals.detail(db, sid, int(root_id))

    @router.post("/reopen")
    def reopen(
        request: Request,
        root_id: Id,
        body: Reopen,
        key: Annotated[Key, Header(alias="Idempotency-Key")],
    ) -> Receipt:
        from app.api.chat import identity

        if body.source_root_id != root_id:
            raise Rejected(409, "source_changed", "请从原任务选择可复用的成果。")
        with task_session(request) as (db, sid):

            def authorize(submission, source):
                user = request.state.identity
                with identity(connect, user) as auth:
                    conversations.authorize(db, auth, user, submission, source=source)
                    return conversations.resolve(auth, user, submission)["images"]

            return commands._execute(
                db,
                sid,
                body,
                key,
                admission_open=accepting(db),
                authorize=authorize,
            )

    return router

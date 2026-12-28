"""Private trial history and commands. Runtime dispatch uses the existing scheduler."""

import os
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response

from app import trials
from app.identity import Rejected
from app.storage import scoped
from contracts.tasks import Counter, Id, Key, Reply, Verification, Wire
from app.operations import reconcile

CommandKey = Annotated[Key, Header(alias="Idempotency-Key")]


def routes(connect, require_session) -> APIRouter:
    router = APIRouter(prefix="/api/v1/trials")

    @contextmanager
    def session(request):
        with connect() as auth, auth.transaction():
            user = require_session(auth, request)
            auth.execute(
                "SELECT set_config('app.scope_id',%s,true)", (str(user.scope.scope_id),)
            )
            with connect("TASK_DATABASE_URL") as db, scoped(db, user.scope):
                yield db, auth, user

    def check_key(request):
        if len(request.headers.getlist("idempotency-key")) != 1:
            raise Rejected(422, "invalid_input", "请只传一个消息键。")

    @router.get("")
    def list_trials(request: Request, include_hidden: bool = False):
        with session(request) as (db, _, user):
            return trials.list_trials(db, user.scope.scope_id, include_hidden)

    @router.post("/plan", status_code=201)
    def plan(body: trials.Plan, request: Request):
        with session(request) as (db, auth, user):
            return trials.plan(db, auth, user, body)

    @router.post("", status_code=201)
    def start(body: trials.Start, key: CommandKey, request: Request):
        check_key(request)
        with session(request) as (db, auth, user):
            return trials.start(
                db,
                auth,
                user,
                body,
                key,
                admission_open=os.getenv("TASK_ADMISSION_OPEN") == "1",
                trial_id=None,
            )

    @router.post("/{trial_id}/continue", status_code=201)
    def resume(trial_id: Id, body: trials.Start, key: CommandKey, request: Request):
        check_key(request)
        with session(request) as (db, auth, user):
            return trials.start(
                db,
                auth,
                user,
                body,
                key,
                admission_open=os.getenv("TASK_ADMISSION_OPEN") == "1",
                trial_id=int(trial_id),
            )

    @router.get("/{trial_id}")
    def detail(trial_id: Id, request: Request):
        with session(request) as (db, _, user):
            return trials.detail(db, user.scope.scope_id, int(trial_id))

    endpoint = "/{trial_id}/tasks/{root_id}/operations/{operation_id}"

    @router.get(endpoint)
    def status(request: Request, trial_id: Id, root_id: Id, operation_id: Id) -> Verification:
        with session(request) as (db, _, user):
            trials._bind_context(db, int(trial_id))
            return reconcile.status(db, user.scope.scope_id, int(root_id), int(operation_id))

    @router.post(endpoint + "/stop")
    def stop_tracking(request: Request, trial_id: Id, root_id: Id, operation_id: Id, body: Wire) -> Verification:
        with session(request) as (db, _, user):
            trials._bind_context(db, int(trial_id))
            return reconcile.status(db, user.scope.scope_id, int(root_id), int(operation_id), stop=True)

    @router.get("/{trial_id}/events")
    def events(
        trial_id: Id,
        request: Request,
        root_id: Id | None = None,
        after: Counter = "0",
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ):
        with session(request) as (db, _, user):
            return trials.events(
                db,
                user.scope.scope_id,
                int(trial_id),
                int(root_id) if root_id else None,
                int(after),
                limit,
            )

    @router.post("/{trial_id}/stop")
    def stop(trial_id: Id, body: trials.Stop, key: CommandKey, request: Request):
        check_key(request)
        with session(request) as (db, _, user):
            return trials.stop(db, user.scope.scope_id, int(trial_id), body, key)

    @router.post("/{trial_id}/replies")
    def reply(trial_id: Id, body: Reply, key: CommandKey, request: Request):
        check_key(request)
        with session(request) as (db, _, user):
            return trials.reply(db, user.scope.scope_id, int(trial_id), body, key)

    @router.post("/{trial_id}/clear", status_code=204)
    def clear(trial_id: Id, request: Request):
        with session(request) as (db, _, user):
            trials.clear(db, user.scope.scope_id, int(trial_id))
        return Response(status_code=204)

    return router

from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response
from pydantic import Field

from app.identity import Rejected
from app.storage import scoped
from contracts.tasks import Wire

from . import _access, load, read, reauthorize, revoke


class Reauthorization(Wire):
    token: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[!-~]+$", repr=False)]


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/jobs/{job_id}")

    @contextmanager
    def session(request, *allowed):
        params = request.query_params
        if set(params).difference(allowed) or len(params.multi_items()) != len(params):
            raise Rejected(422, "invalid_input", "请检查查询参数。")
        with connect() as auth, connect("TASK_DATABASE_URL") as db:
            scope = current_identity(auth, request).scope

            def recheck():
                if current_identity(auth, request).scope != scope:
                    raise Rejected(403, "forbidden", "当前身份或空间已变化。")

            try:
                yield db, scope, recheck
            except PermissionError:
                raise Rejected(403, "forbidden", "当前空间已不可用。") from None

    @router.get("")
    def detail(request: Request, job_id: UUID):
        with session(request) as (db, scope, _), scoped(db, scope):
            job = load(db, scope, job_id)
            authorization = None
            try:
                _access(db, scope, job)
            except Rejected as exc:
                authorization = {"code": exc.code, "message": str(exc)}
            return {
                "job_id": job.job_id,
                "root_id": str(job.root_id),
                "state": job.state,
                "operation_id": str(job.operation_id),
                "version": job.version,
                "read_at": job.read_at,
                "authorization": authorization,
                "shared": job.ref.origin == "shared",
            }

    @router.get("/result")
    async def result(
        request: Request, job_id: UUID, cursor: Annotated[str | None, Query(max_length=256)] = None
    ):
        with session(request, "cursor") as (db, scope, recheck):
            data = await read(db, scope, job_id, cursor=cursor)
            recheck()
            return data

    @router.post("/reauthorize", status_code=204)
    async def authorize(request: Request, job_id: UUID, body: Reauthorization):
        with session(request) as (db, manager, recheck):
            await reauthorize(db, manager, job_id, body.token, authorize=recheck)
        return Response(status_code=204)

    @router.delete("/authorization", status_code=204)
    def remove_authorization(request: Request, job_id: UUID):
        with session(request) as (db, manager, _):
            revoke(db, manager, job_id)
        return Response(status_code=204)

    return router

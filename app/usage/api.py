"""Member progress and workspace-administrator reconciliation."""

from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request

from app import usage
from app.identity import Rejected
from contracts.models.chat import IDENTIFIER
from contracts.tasks import Id

Account = Literal["formal", "trial"]
Offset = Annotated[int, Query(ge=0, le=2**31 - 1)]


def administrator(db, request):
    scope = request.state.identity.scope
    if not db.execute(
        "SELECT in_space(%s,%s,true)", (scope.org_id, scope.workspace_id)
    ).fetchone()[0]:
        raise Rejected(403, "forbidden", "仅当前空间管理员可核对空间模型用量。")


def routes(task_session):
    router = APIRouter(prefix="/api/v1/usage")

    @router.get("")
    def personal(
        request: Request,
        account: Account = "formal",
        root_id: Id | None = None,
        offset: Offset = 0,
    ):
        with task_session(request, "account", "root_id", "offset") as (db, _):
            return usage.report(
                db, account == "trial", offset, root=int(root_id) if root_id else None
            )

    @router.get("/shared")
    def shared(request: Request, account: Account = "formal", offset: Offset = 0):
        with task_session(request, "account", "offset") as (db, _):
            administrator(db, request)
            return usage.report(db, account == "trial", offset, shared=True)

    @router.get("/shared/requests")
    def receipts(
        request: Request,
        asset_id: Id,
        version: Annotated[int, Query(ge=1, le=2**31 - 1)],
        account: Account = "formal",
        provider: Annotated[str, Query(pattern=IDENTIFIER)] | None = None,
        offset: Offset = 0,
    ):
        with task_session(
            request, "asset_id", "version", "account", "provider", "offset"
        ) as (db, _):
            administrator(db, request)
            return usage.receipts(
                db, account == "trial", int(asset_id), version, offset, provider
            )

    return router

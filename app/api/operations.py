"""Public probes and a session-only operations snapshot."""

import psycopg
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.identity import Rejected
from app.operations.health import status


def routes(connect, require_session):
    router = APIRouter()

    @router.get("/healthz")
    def alive(response: Response):
        response.headers["Cache-Control"] = "no-store"
        return {"alive": True}

    @router.get("/readyz", responses={503: {"description": "Execution unavailable"}})
    def ready():
        try:
            with connect("MONITOR_DATABASE_URL") as db:
                available = status(db)
        except (psycopg.Error, Rejected, ValueError):
            available = False
        return JSONResponse(
            {"ready": available},
            status_code=200 if available else 503,
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/v1/operations")
    def operations(request: Request):
        with connect() as auth:
            user = require_session(auth, request)
            if (
                user.role not in {"owner", "admin"}
                or user.spaces[user.scope.workspace_id].kind != "public"
            ):
                raise Rejected(403, "forbidden", "请使用公共空间的组织管理员会话。")
        with connect("MONITOR_DATABASE_URL") as db:
            return status(db, details=True)

    return router

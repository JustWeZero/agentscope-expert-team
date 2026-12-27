"""Same-origin Web and API entry point. Run with uvicorn app.api:app."""

import logging
import os
import uuid
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from app import identity
from app.identity import Rejected

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
COOKIE = "aet_session"
DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
logger = logging.getLogger("uvicorn.error")


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)


class Setup(Credentials):
    setup_key: str = Field(default="", max_length=1024)


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    workspace_id: str = Field(pattern="^[1-9][0-9]{0,18}$", max_length=19)


def error(request: Request, status: int, code: str, message: str):
    return JSONResponse(
        {
            "error": {
                "code": code,
                "message": message,
                "request_id": request.state.request_id,
            }
        },
        status,
    )


@app.exception_handler(Rejected)
async def rejected(request: Request, exc: Rejected):
    return error(request, exc.status, exc.code, str(exc))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    return error(request, 422, "invalid_input", "请求格式有误，请检查输入。")


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 405:
        return error(request, 405, "method_not_allowed", "请检查请求方法。")
    return error(request, exc.status_code, "not_found", "找不到此地址。")


def check_request(request: Request):
    if request.url.scheme != "https" and request.url.hostname not in {
        "localhost",
        "127.0.0.1",
        "::1",
    }:
        raise Rejected(403, "unsafe_request", "请使用安全连接访问本站。")
    if request.method == "POST":
        headers = request.headers
        origin = headers.get("origin")
        if (
            headers.get("x-requested-with") != "aet-web"
            or headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
            or (
                origin is not None
                and origin != f"{request.url.scheme}://{headers.get('host')}"
            )
        ):
            raise Rejected(403, "unsafe_request", "请从本站重新提交。")


@app.middleware("http")
async def protect(request: Request, call_next):
    request.state.request_id = uuid.uuid4().hex
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    try:
        check_request(request)
        response = await call_next(request)
    except Rejected as exc:
        response = await rejected(request, exc)
    except psycopg.Error as exc:
        logger.warning(
            "Database error %s (%s)",
            request.state.request_id,
            exc.sqlstate or type(exc).__name__,
        )
        response = error(request, 503, "unavailable", "服务暂不可用，请稍后重试。")
    except Exception as exc:  # noqa: BLE001 - never expose raw exceptions or request bodies
        logger.error(
            "Request failed %s (%s)", request.state.request_id, type(exc).__name__
        )
        response = error(request, 500, "internal_error", "请保留请求号并联系部署方。")
    response.headers["X-Request-ID"] = request.state.request_id
    response.headers["Cache-Control"] = "no-store"
    return response


def connect():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise Rejected(503, "unavailable", "请联系部署方配置数据库。")
    return psycopg.connect(url, autocommit=True, connect_timeout=5)


def active_token(request: Request):
    return request.cookies.get(COOKIE, "")


def signed_in(
    request: Request, response: Response, result: tuple[identity.Identity, str]
):
    context, token = result
    response.set_cookie(
        COOKIE,
        token,
        max_age=43200,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )
    return context.public()


@app.get("/api/v1/system/info")
def info():
    with connect() as db:
        current = identity.state(db)
        return {
            "setup_state": current,
            "setup_key_required": current == "required" and identity.needs_key(),
            "setup_email_verification_required": False,
        }


@app.post("/api/v1/auth/setup", status_code=201)
def setup(body: Setup, request: Request, response: Response):
    with connect() as db:
        return signed_in(
            request,
            response,
            identity.setup(
                db, body.email, body.password, body.setup_key, active_token(request)
            ),
        )


@app.post("/api/v1/auth/login")
def login(body: Credentials, request: Request, response: Response):
    with connect() as db:
        return signed_in(
            request,
            response,
            identity.login(db, body.email, body.password, active_token(request)),
        )


@app.get("/api/v1/auth/me")
def me(request: Request):
    with connect() as db:
        return identity.authenticate(db, active_token(request)).public()


@app.post("/api/v1/auth/workspace")
def select_workspace(body: Selection, request: Request):
    with connect() as db:
        return identity.authenticate(
            db, active_token(request), int(body.workspace_id)
        ).public()


@app.post("/api/v1/auth/logout", status_code=204)
def logout(request: Request, response: Response):
    with connect() as db:
        identity.logout(db, active_token(request))
    response.delete_cookie(
        COOKIE, httponly=True, secure=request.url.scheme == "https", samesite="strict"
    )


if DIST.is_dir():
    app.mount("/", StaticFiles(directory=DIST, html=True))

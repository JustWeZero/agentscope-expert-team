"""Same-origin Web and API entry point. Run with uvicorn app.api:app."""

import logging
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import psycopg
from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException

from app import events as subscription
from app import identity
from app.identity import Rejected, registration, tokens
from app.storage import scoped
from app.tasks import commands, queries
from contracts import tasks

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
COOKIE = os.getenv("AET_SESSION_COOKIE", "aet_session")
DIST = Path(
    os.getenv("AET_WEB_DIST") or Path(__file__).resolve().parents[2] / "web" / "dist"
)
logger = logging.getLogger("uvicorn.error")


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    email: str = Field(max_length=320)
    password: str = Field(max_length=1024)


class Setup(Credentials):
    setup_key: str = Field(default="", max_length=1024)


class Registration(Credentials):
    invite_token: str = Field(default="", max_length=128)


class RegistrationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: registration.Mode


class Invitation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    email: str = Field(max_length=320)
    role: registration.Role


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    workspace_id: str = Field(pattern="^[1-9][0-9]{0,18}$", max_length=19)


class PersonalKey(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    expires_at: AwareDatetime

    @field_validator("expires_at", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("Expected an ISO 8601 timestamp")
        return value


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
    if request.method in {"POST", "PATCH", "DELETE"}:
        headers = request.headers
        origin = headers.get("origin")
        if (
            headers.get("x-requested-with") != "aet-web"
            or (
                request.method in {"POST", "PATCH"}
                and headers.get("content-type", "").split(";")[0].strip().lower()
                != "application/json"
            )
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


def connect(setting="DATABASE_URL"):
    url = os.getenv(setting)
    if not url:
        raise Rejected(503, "unavailable", "请联系部署方配置数据库。")
    return psycopg.connect(url, autocommit=True, connect_timeout=5)


def active_token(request: Request):
    if "authorization" in request.headers:
        raise Rejected(403, "session_required", "请使用登录会话完成此操作。")
    return request.cookies.get(COOKIE, "")


def current_identity(db: psycopg.Connection, request: Request) -> identity.Identity:
    headers = request.headers.getlist("authorization")
    if headers:
        match = re.fullmatch(r"(?i:Bearer) +(aet_[a-zA-Z0-9_-]{43})", headers[0])
        if len(headers) != 1 or not match:
            raise Rejected(401, "unauthenticated", "请检查个人 API 密钥。")
        user = tokens.authenticate(db, match[1])
    else:
        user = identity.authenticate(db, active_token(request))
    path = request.path_params
    if (
        "org_id" in path and path["org_id"] != str(user.scope.org_id)
        or "workspace_id" in path and path["workspace_id"] != str(user.scope.workspace_id)
    ):
        raise Rejected(403, "forbidden", "凭证与请求的组织或工作空间不符。")
    return user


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


@app.get("/api/v1/auth/registration")
def registration_policy():
    with connect() as db:
        return {"mode": registration.mode(db)}


@app.patch("/api/v1/auth/registration")
def set_registration_policy(body: RegistrationPolicy, request: Request):
    with connect() as db:
        return {"mode": registration.change_mode(db, active_token(request), body.mode)}


@app.post("/api/v1/auth/invitations", status_code=201)
def invite(body: Invitation, request: Request):
    with connect() as db:
        return registration.invite(db, active_token(request), body.email, body.role)


@app.post("/api/v1/auth/register", status_code=201)
def register(body: Registration, request: Request, response: Response):
    with connect() as db:
        return signed_in(
            request,
            response,
            registration.register(
                db, body.email, body.password, body.invite_token, active_token(request)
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
        return current_identity(db, request).public()


@contextmanager
def key_session(request: Request):
    token = active_token(request)
    with connect() as db, db.transaction():
        scope = identity.authenticate(db, token).scope
        if (
            request.headers.get("x-workspace-id", str(scope.workspace_id)) != str(scope.workspace_id)
            or request.headers.get("x-expected-principal-id", str(scope.principal_id)) != str(scope.principal_id)
        ):
            raise Rejected(403, "forbidden", "当前登录账号或空间已变化，请刷新。")
        yield db, scope


@app.post("/api/v1/auth/keys", status_code=201)
def issue_key(body: PersonalKey, request: Request):
    with key_session(request) as (db, scope):
        return tokens.issue(db, scope, body.name, body.expires_at)


@app.get("/api/v1/auth/keys")
def list_keys(request: Request):
    with key_session(request) as (db, scope):
        return {"keys": tokens.list_keys(db, scope)}


@app.delete("/api/v1/auth/keys/{key_id}", status_code=204)
def revoke_key(key_id: tasks.Id, request: Request):
    with key_session(request) as (db, scope):
        tokens.revoke(db, scope, int(key_id))
    return Response(status_code=204)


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


CommandKey = Annotated[tasks.Key, Header(alias="Idempotency-Key")]


@contextmanager
def task_session(request: Request, *allowed_query: str):
    params = request.query_params
    if set(params).difference(allowed_query) or len(params.multi_items()) != len(
        params
    ):
        raise Rejected(422, "invalid_input", "请检查查询参数。")
    if len(request.headers.getlist("idempotency-key")) > 1:
        raise Rejected(422, "invalid_input", "请只传一个消息键。")
    with connect() as auth:
        scope = current_identity(auth, request).scope
    with connect("TASK_DATABASE_URL") as db:
        try:
            with scoped(db, scope):
                yield db, scope.scope_id
        except PermissionError as exc:
            raise Rejected(403, "forbidden", "无权访问此空间，请联系管理员。") from exc


@app.get("/api/v1/conversations")
def conversations(request: Request):
    with task_session(request) as (db, s):
        return queries.conversations(db, s)


@app.patch("/api/v1/conversations/{conversation_id}", status_code=204)
def rename(conversation_id: tasks.Id, body: tasks.Rename, request: Request):
    with task_session(request) as (db, s):
        commands.rename_conversation(db, s, int(conversation_id), body.title.strip())
    return Response(status_code=204)


@app.delete("/api/v1/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: tasks.Id, request: Request):
    with task_session(request) as (db, s):
        commands.delete_conversation(db, s, int(conversation_id))
    return Response(status_code=204)


SCOPED_TASK = "/api/v1/organizations/{org_id}/workspaces/{workspace_id}/tasks/{root_id}"


@app.get(SCOPED_TASK + "/stream")
@app.get("/api/v1/tasks/{root_id}/stream")
def stream(
    root_id: tasks.Id,
    request: Request,
    after: tasks.Counter = "0",
    last_event_id: Annotated[tasks.Counter | None, Header()] = None,
):
    return subscription.stream(request, task_session, root_id, last_event_id or after)


@app.post("/api/v1/tasks")
def submit(body: tasks.Submit, key: CommandKey, request: Request) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.submit(
            db, s, body, key, os.getenv("TASK_ADMISSION_OPEN") == "1"
        )


@app.get(SCOPED_TASK)
@app.get("/api/v1/tasks/{root_id}")
def snapshot(root_id: tasks.Id, request: Request) -> tasks.Snapshot:
    with task_session(request) as (db, s):
        return queries.snapshot(db, s, int(root_id))


@app.get(SCOPED_TASK + "/snapshot.json")
def download_snapshot(root_id: tasks.Id, request: Request):
    result = snapshot(root_id, request)
    return Response(
        result.model_dump_json(),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="task-{root_id}.json"'},
    )


@app.get("/api/v1/tasks/{root_id}/events")
def events(
    root_id: tasks.Id,
    request: Request,
    after: tasks.Counter = "0",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> tasks.EventPage:
    with task_session(request, "after", "limit") as (db, s):
        return queries.events(db, s, int(root_id), int(after), limit)


@app.post("/api/v1/tasks/{root_id}/cancel")
def cancel(
    root_id: tasks.Id, body: tasks.Cancel, key: CommandKey, request: Request
) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.cancel(db, s, int(root_id), body, key)


@app.get("/api/v1/task-receipts")
def lookup(
    command: tasks.Operation, key: CommandKey, request: Request
) -> tasks.Receipt:
    with task_session(request, "command") as (db, s):
        return commands.receipt_by_key(db, s, command, key)


@app.get("/api/v1/task-receipts/{receipt_id}")
def receipt(receipt_id: uuid.UUID, request: Request) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.receipt_by_id(db, s, receipt_id)


if DIST.is_dir():
    app.mount("/", StaticFiles(directory=DIST, html=True))

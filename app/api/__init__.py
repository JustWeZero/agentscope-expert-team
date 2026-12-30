"""Same-origin Web and API entry point. Run with uvicorn app.api:app."""

import logging
from time import monotonic
import os
import re
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from app.tasks.admission import accepting
from fastapi import FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)
from starlette.exceptions import HTTPException

from app.jobs import callback as job_callback
from app.jobs import adopt, cancel as job_cancel
from app.jobs.results.routes import routes as job_results
from app import events as subscription
from app import identity, members, preferences, search
from app.connectors.catalog import routes as connections
from app.connectors import operations as external_operations
from app.connectors import mcp as single_mcp
from app.api import models, operations
from app.goals import api as goals_api
from app.identity import Rejected, registration, tokens
from app.members import avatar
from app.operations import reconcile, repair
from app.spaces import management
from app.storage import scoped
from app.tasks import commands, queries
from app.usage import api as usage_api
from contracts import tasks

from . import agents, capabilities, chat, distribution, files, graph, inbox, memory, results, shared, trials, variables
from . import history as history_api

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


class Login(Credentials):
    workspace_id: tasks.Id | None = None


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
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        headers = request.headers
        origin = headers.get("origin")
        if (
            (headers.get("x-requested-with") != "aet-web" and not (
                request.method == "POST" and origin is None and "cookie" not in headers
                and re.fullmatch(r"/api/v1/job-callbacks/[1-9][0-9]*/[1-9][0-9]*", request.url.path)
            ))
            or (
                request.method in {"POST", "PUT", "PATCH"}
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
    started = monotonic()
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
    if os.getenv("AET_TRACE") == "1":
        logger.info("request=%s route=%s status=%d elapsed_ms=%.1f", request.state.request_id,
                    getattr(request.scope.get("route"), "path", "unmatched"),
                    response.status_code, (monotonic() - started) * 1000)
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
    check_workspace(request, user.scope)
    return user


def require_session(db: psycopg.Connection, request: Request) -> identity.Identity:
    user = identity.authenticate(db, active_token(request))
    check_workspace(request, user.scope)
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
def login(body: Login, request: Request, response: Response):
    with connect() as db:
        return signed_in(
            request,
            response,
            identity.login(
                db, body.email, body.password, active_token(request),
                int(body.workspace_id) if body.workspace_id else None,
            ),
        )


@app.get("/api/v1/auth/me")
def me(request: Request):
    with connect() as db:
        return current_identity(db, request).public()


@app.get("/api/v1/settings")
def settings(request: Request):
    with connect() as db, db.transaction():
        return preferences.read(db, current_identity(db, request))


@app.patch("/api/v1/settings")
def update_settings(body: preferences.Preferences, request: Request):
    with connect() as db:
        return preferences.write(db, lambda: current_identity(db, request), body)


@app.post("/api/v1/settings/prompts", status_code=201)
def create_prompt(body: preferences.CreatePrompt, request: Request):
    with connect() as db:
        return preferences.write(db, lambda: current_identity(db, request), body)


@app.patch("/api/v1/settings/prompts/{prompt_id}")
def edit_prompt(prompt_id: tasks.Id, body: preferences.Prompt, request: Request):
    with connect() as db:
        return preferences.write(db, lambda: current_identity(db, request), body, int(prompt_id))


@app.delete("/api/v1/settings/prompts/{prompt_id}", status_code=204)
def delete_prompt(prompt_id: tasks.Id, request: Request):
    with connect() as db:
        preferences.write(db, lambda: current_identity(db, request), None, int(prompt_id))
    return Response(status_code=204)


@contextmanager
def key_session(request: Request):
    token = active_token(request)
    with connect() as db, db.transaction():
        scope = identity.authenticate(db, token).scope
        check_workspace(request, scope)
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


def check_workspace(request: Request, scope):
    for header, actual in (
        ("x-workspace-id", scope.workspace_id),
        ("x-expected-principal-id", scope.principal_id),
    ):
        expected = request.headers.getlist(header)
        if expected and expected != [str(actual)]:
            raise Rejected(403, "forbidden", "账号或空间已变化，请刷新后重试。")


@contextmanager
def space_session(request: Request):
    with connect() as db, db.transaction():
        if request.method != "GET":
            db.execute("SELECT 1 FROM organization FOR NO KEY UPDATE")
        user = identity.authenticate(db, active_token(request))
        check_workspace(request, user.scope)
        yield db, user


class NewSpace(tasks.Wire):
    name: Annotated[str, Field(max_length=40), AfterValidator(tasks.nonblank)]


class Archive(tasks.Wire):
    replacement_id: tasks.Id | None = None


class Candidate(tasks.Wire):
    principal_id: tasks.Id


class Membership(tasks.Wire):
    role: Literal["member", "admin"]


class Avatar(tasks.Wire):
    rgba: str = Field(max_length=49152)


@app.post("/api/v1/spaces", status_code=201)
def create_space(body: NewSpace, request: Request):
    with space_session(request) as (db, user):
        return management.create(db, user, body.name.strip())


@app.post("/api/v1/spaces/{wid}/archive", status_code=204)
def archive_space(wid: tasks.Id, body: Archive, request: Request):
    with space_session(request) as (db, user):
        replacement = int(body.replacement_id) if body.replacement_id else None
        management.archive(db, user, int(wid), replacement)


@app.delete("/api/v1/spaces/{wid}", status_code=204)
def delete_space(wid: tasks.Id, request: Request, replacement_id: tasks.Id | None = None):
    archive_space(wid, Archive(replacement_id=replacement_id), request)


@app.get("/api/v1/spaces/{wid}/members")
def space_members(wid: tasks.Id, request: Request):
    with space_session(request) as (db, user):
        return {"members": members.directory(db, user, int(wid))}


@app.get("/api/v1/spaces/{wid}/candidates")
def candidates(wid: tasks.Id, request: Request):
    with space_session(request) as (db, user):
        return {"candidates": members.directory(db, user, int(wid), candidates=True)}


@app.post("/api/v1/spaces/{wid}/invitations", status_code=201)
def invite_member(wid: tasks.Id, body: Candidate, request: Request):
    with space_session(request) as (db, user):
        return members.invite(db, user, int(wid), int(body.principal_id))


@app.delete("/api/v1/spaces/{wid}/invitations/{pid}", status_code=204)
def withdraw_invitation(wid: tasks.Id, pid: tasks.Id, request: Request):
    with space_session(request) as (db, user):
        members.withdraw(db, user, int(wid), int(pid))


@app.patch("/api/v1/spaces/{wid}/members/{pid}", status_code=204)
def member_role(wid: tasks.Id, pid: tasks.Id, body: Membership, request: Request):
    with space_session(request) as (db, user):
        members.change(db, user, int(wid), int(pid), body.role)


@app.delete("/api/v1/spaces/{wid}/members/{pid}", status_code=204)
def remove_member(wid: tasks.Id, pid: tasks.Id, request: Request):
    with space_session(request) as (db, user):
        members.change(db, user, int(wid), int(pid), None)


@app.post("/api/v1/auth/avatar", status_code=204)
def upload_avatar(body: Avatar, request: Request):
    with space_session(request) as (db, user):
        avatar.upload(db, user, body.rgba)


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
        request.state.identity = current_identity(auth, request)
        scope = request.state.identity.scope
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


@app.post("/api/v1/search")
def personal_search(request: Request, body: search.Query):
    with task_session(request) as (db, scope):
        return search.find(db, scope, body)


@app.get("/api/v1/conversations/{conversation_id}/instances")
def conversation_instances(
    conversation_id: tasks.Id,
    resource_id: tasks.Id,
    version: Annotated[int, Query(ge=1, le=2**31 - 1)],
    request: Request,
):
    from app import instances

    with task_session(request, "resource_id", "version") as (db, s):
        return instances.items(db, s, int(conversation_id), int(resource_id), version)


@app.get("/api/v1/questions")
def questions(request: Request) -> tasks.Inbox:
    with task_session(request) as (db, s):
        return tasks.Inbox(questions=queries.questions(db, s))


@app.get("/api/v1/tasks/{root_id}/operations/{operation_id}")
def operation(request: Request, root_id: tasks.Id, operation_id: tasks.Id) -> tasks.Verification:
    with task_session(request) as (db, scope):
        return reconcile.status(db, scope, int(root_id), int(operation_id))


@app.post("/api/v1/tasks/{root_id}/operations/{operation_id}/stop")
def stop_operation(
    request: Request, root_id: tasks.Id, operation_id: tasks.Id, body: tasks.Wire
) -> tasks.Verification:
    with task_session(request) as (db, scope):
        return reconcile.status(db, scope, int(root_id), int(operation_id), stop=True)


@app.get("/api/v1/tasks/{root_id}/results/{ref}")
def result_segment(
    request: Request, root_id: tasks.Id, ref: uuid.UUID, task_id: tasks.Id,
    attempt_no: Annotated[int,Query(ge=1,le=2**31-1)],
    revision_no: Annotated[int,Query(ge=1,le=2**31-1)],
    version: Annotated[int,Query(ge=1,le=2**31-1)],
    offset: Annotated[int,Query(ge=-1000000,le=1000000)]=0,
    limit: Annotated[int,Query(ge=1,le=16384)]=4096,
) -> tasks.Segment:
    from app.tools.results import read_segment

    with task_session(request, "task_id","attempt_no","revision_no","version","offset","limit") as (db,s):
        return read_segment(db,s,root_id,ref,task_id,attempt_no,revision_no,version,offset,limit)


@app.post("/api/v1/tasks/{root_id}/replies")
def reply(
    root_id: tasks.Id, body: tasks.Reply, key: CommandKey, request: Request
) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.reply(db, s, int(root_id), body, key)


@app.get("/api/v1/conversations/{conversation_id}")
def conversation(conversation_id: tasks.Id, request: Request) -> tasks.Conversation:
    with task_session(request) as (db, s):
        return queries.conversation(db, s, int(conversation_id))


@app.get("/api/v1/conversations/{conversation_id}/stream")
def conversation_stream(
    conversation_id: tasks.Id,
    request: Request,
    after: tasks.Counter = "0",
    last_event_id: Annotated[tasks.Counter | None, Header()] = None,
):
    return subscription.stream(
        request, task_session, conversation_id, last_event_id or after, conversation=True
    )


@app.get("/api/v1/conversations/{conversation_id}/events")
def conversation_events(
    conversation_id: tasks.Id,
    request: Request,
    after: tasks.Counter = "0",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> tasks.ConversationPage:
    with task_session(request, "after", "limit") as (db, s):
        return queries.events(db, s, int(conversation_id), int(after), limit, conversation=True)


@app.patch("/api/v1/conversations/{conversation_id}", status_code=204)
def rename(conversation_id: tasks.Id, body: tasks.Rename, request: Request):
    with task_session(request) as (db, s):
        commands.rename_conversation(db, s, int(conversation_id), body.title.strip())
    return Response(status_code=204)


@app.delete("/api/v1/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: tasks.Id, request: Request):
    from app.conversations import files

    with task_session(request) as (db, s):
        commands.delete_conversation(db, s, int(conversation_id))
        keys = files.pending_disposal(db, s)
    files.collect(connect, request.state.identity.scope, keys)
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
        def authorize():
            from app.conversations import authorize as check

            user = request.state.identity
            with chat.identity(connect, user) as auth:
                return check(db, auth, user, body)

        return commands.submit(
            db, s, body, key, accepting(db), authorize=authorize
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


@app.post("/api/v1/tasks/{root_id}/retry")
def retry(
    root_id: tasks.Id, body: tasks.Retry, key: CommandKey, request: Request
) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.change_attempt(
            db, s, int(root_id), body, key, accepting(db)
        )


@app.post("/api/v1/tasks/{root_id}/revise")
def revise(
    root_id: tasks.Id, body: tasks.ReviseInput, key: CommandKey, request: Request
) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.change_attempt(
            db, s, int(root_id), body, key, accepting(db)
        )


@app.post("/api/v1/tasks/{root_id}/guides")
def guide(
    root_id: tasks.Id,
    body: tasks.GuideInput | tasks.QuestionGuideInput,
    key: CommandKey,
    request: Request,
) -> tasks.InputReceipt:
    from app.instances.control import add_input

    with task_session(request) as (db, s):
        return add_input(
            db,
            s,
            int(root_id),
            body,
            key,
            admission_open=accepting(db),
        )


@app.post("/api/v1/tasks/{root_id}/follow-ups")
def follow_up(
    root_id: tasks.Id, body: tasks.FollowUpInput, key: CommandKey, request: Request
) -> tasks.InputReceipt:
    from app.instances.control import add_input

    with task_session(request) as (db, s):
        return add_input(
            db,
            s,
            int(root_id),
            body,
            key,
            admission_open=accepting(db),
        )


@app.get("/api/v1/task-receipts")
def lookup(
    command: tasks.Operation, key: CommandKey, request: Request
) -> tasks.Receipt | tasks.InputReceipt:
    with task_session(request, "command") as (db, s):
        if command in ("guide", "follow_up"):
            from app.instances.control import find_input

            return find_input(db, s, command, key)
        return commands.receipt_by_key(db, s, command, key)


@app.get("/api/v1/task-receipts/{receipt_id}")
def receipt(receipt_id: uuid.UUID, request: Request) -> tasks.Receipt:
    with task_session(request) as (db, s):
        return commands.receipt_by_id(db, s, receipt_id)


app.include_router(job_callback.routes(connect))
app.include_router(adopt.routes(connect, current_identity))
app.include_router(job_cancel.routes(connect, current_identity))
app.include_router(repair.routes(connect, current_identity))
app.include_router(job_results(connect, current_identity))
app.include_router(usage_api.routes(task_session))
app.include_router(models.routes(connect, current_identity))
app.include_router(models.routes(connect, current_identity,shared=True))
app.include_router(variables.routes(connect, current_identity))
app.include_router(capabilities.routes(connect, current_identity))
app.include_router(connections.routes(connect, current_identity))
app.include_router(connections.routes(connect, current_identity, shared=True))
app.include_router(single_mcp.routes(connect, current_identity))
app.include_router(external_operations.routes(connect, current_identity))
app.include_router(external_operations.routes(connect, current_identity, trial=True))
app.include_router(agents.routes(connect, require_session))
app.include_router(shared.routes(connect,current_identity))
app.include_router(distribution.routes(connect, require_session))
app.include_router(trials.routes(connect, require_session))
app.include_router(chat.routes(connect, current_identity))
app.include_router(files.routes(connect, current_identity))
app.include_router(results.routes(task_session))
app.include_router(memory.routes(task_session))
app.include_router(inbox.routes(task_session))
app.include_router(history_api.routes(task_session))
app.include_router(operations.routes(connect, require_session))
app.include_router(graph.routes(task_session))
app.include_router(goals_api.routes(task_session, connect))


if DIST.is_dir():
    app.mount("/", StaticFiles(directory=DIST, html=True))

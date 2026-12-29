import json
import os
import re
import time
from dataclasses import dataclass, field
from hmac import compare_digest, digest
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Path, Request, Response
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from app.identity import Rejected
from app.jobs import state
from app.storage import Scope, scoped
from contracts.callbacks import BODY_LIMIT, TIME_WINDOW_SECONDS, decode, signing_input
from contracts.jobs import Status, matches_remote_id
from contracts.tasks import Id
from contracts.tools.mcp import payload

ConnectionVersion = Annotated[int, Path(ge=1, le=2**31 - 1)]
LIVE = {"accepted", "running"}


@dataclass(frozen=True)
class Config:
    key: bytes = field(repr=False)
    authoritative: bool = False


def blocked():
    return Rejected(403, "callback_rejected", "无法核实回调连接、签名或作业身份。")


def configuration(connection_id, version):
    try:
        configs = json.loads(os.getenv("AET_JOB_CALLBACKS", "{}"))
        route = f"{connection_id}:{version}"
        entry = configs[route]
        key = entry["secret"]
        authoritative = entry.get("authoritative", False)
        if not re.fullmatch(r"[0-9a-fA-F]{64}", key) or type(authoritative) is not bool:
            raise ValueError
        if any(
            name != route
            and isinstance(other, dict)
            and isinstance(other.get("secret"), str)
            and other["secret"].lower() == key.lower()
            for name, other in configs.items()
        ):
            raise ValueError
        return Config(bytes.fromhex(key), authoritative)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise blocked() from None


def verify(request, key, connection_id, version, raw):
    timestamps = request.headers.getlist("x-job-timestamp")
    signatures = request.headers.getlist("x-job-signature")
    if len(timestamps) != 1 or len(signatures) != 1:
        raise blocked()
    timestamp, signature = timestamps[0], signatures[0]
    if (
        not re.fullmatch(r"[1-9][0-9]{0,11}", timestamp)
        or abs(time.time() - int(timestamp)) > TIME_WINDOW_SECONDS
        or not re.fullmatch(r"[0-9a-f]{64}", signature)
    ):
        raise blocked()
    signed = signing_input(connection_id, version, timestamp, raw)
    if not compare_digest(digest(key, signed, "sha256").hex(), signature):
        raise blocked()


def apply(db, scope, job_id, notice, authoritative):
    row = db.execute(
        """SELECT state,remote_id,callback_seq,hint_remote_id,hint_seq
           FROM external_job WHERE (scope_id,job_id)=(%s,%s) FOR UPDATE""",
        (scope.scope_id, job_id),
    ).fetchone()
    if not row:
        raise blocked()
    current, remote_id, sequence, previous_hint, hint_seq = row
    observation = None
    if authoritative and notice.observation is not None:
        try:
            observation = Status.from_reply(notice.observation, notice.operation_id, notice.remote_id)
            json.dumps(observation.data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if b"\\u0000" in payload(observation.data, 65536):
                raise ValueError
        except ValueError:
            raise blocked() from None
    if current in {"sending", "unknown"} and remote_id is None:
        if notice.sequence == hint_seq and not matches_remote_id(previous_hint, notice.remote_id):
            raise blocked()
        if notice.sequence > hint_seq:
            db.execute(
                """UPDATE external_job SET hint_seq=%s,hint_remote_id=%s
                   WHERE (scope_id,job_id)=(%s,%s)""",
                (notice.sequence, Jsonb(notice.remote_id), scope.scope_id, job_id),
            )
        return 425, False
    if not matches_remote_id(remote_id, notice.remote_id):
        raise blocked()
    if notice.sequence <= sequence:
        return 204, False
    if current not in LIVE:
        if observation is not None and current in ("stopped", "timed_out"):
            from app.jobs.cancel import reconcile_late

            reconcile_late(db, job_id, observation)
            db.execute("UPDATE external_job SET callback_seq=%s WHERE job_id=%s", (notice.sequence, job_id))
        return 204, False
    advanced = False
    if observation is not None and observation.state != "accepted":
        advanced = state.observe(db, job_id, observation.state, observation.data)
    db.execute(
        """UPDATE external_job SET callback_seq=%s,
               next_poll_at=CASE WHEN %s THEN next_poll_at
                   ELSE least(next_poll_at, greatest(clock_timestamp(),accepted_at+interval '2 seconds')) END
           WHERE (scope_id,job_id)=(%s,%s)""",
        (notice.sequence, advanced, scope.scope_id, job_id),
    )
    return 204, advanced and observation.state == "succeeded"


def receive(connect, connection_id, version, notice, authoritative):
    with connect("TASK_DATABASE_URL") as db:
        row = db.execute(
            "SELECT * FROM job_callback_target(%s,%s,%s)",
            (int(notice.operation_id), int(connection_id), version),
        ).fetchone()
        if not row:
            raise blocked()
        scope, job_id = Scope(*row[:4]), row[4]
        try:
            with scoped(db, scope):
                status, completed = apply(db, scope, job_id, notice, authoritative)
            return status, scope, job_id if completed else None
        except PermissionError:
            raise blocked() from None


async def prefetch_after_callback(connect, scope, job_id):
    from app.jobs.results import prefetch

    with connect("TASK_DATABASE_URL") as db:
        await prefetch(db, scope, job_id)


def routes(connect):
    router = APIRouter(prefix="/api/v1/job-callbacks")

    @router.post("/{connection_id}/{version}", status_code=204)
    async def callback(
        request: Request, background_tasks: BackgroundTasks, connection_id: Id, version: ConnectionVersion
    ):
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json" or request.query_params:
            raise Rejected(422, "invalid_callback", "请使用 JSON 正文发送回调。")
        config = configuration(connection_id, version)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > BODY_LIMIT:
                raise Rejected(413, "invalid_callback", "回调正文超过大小限制。")
            raw.extend(chunk)
        verify(request, config.key, connection_id, version, bytes(raw))
        try:
            notification = decode(raw)
        except (UnicodeError, ValueError, RecursionError):
            raise Rejected(422, "invalid_callback", "请检查回调格式、作业编号与事件序号。") from None
        status, scope, job_id = await run_in_threadpool(
            receive,
            connect,
            connection_id,
            version,
            notification,
            config.authoritative,
        )
        if job_id is not None:
            background_tasks.add_task(prefetch_after_callback, connect, scope, job_id)
        return Response(status_code=status)

    return router

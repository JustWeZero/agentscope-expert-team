import asyncio
import binascii
import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID

from app.connectors import security
from app.connectors.capabilities import CapabilityDenied, ResultUnknown, ToolFailed
from app.connectors.security import job_read
from app.credentials import CredentialUnavailable, seal, unseal
from app.identity import Rejected
from app.jobs.throttle import verification
from app.jobs import state
from app.storage import Scope, scoped
from contracts.agents import ConnectionRef
from contracts.jobs import Status
from contracts.tools.mcp import payload

PAGE_SIZE = 4096
GRANT_MINUTES = 15
PREFETCH_WINDOW = timedelta(minutes=5)
LIVE = {"accepted", "running"}


@dataclass(frozen=True)
class Job:
    job_id: UUID
    root_id: int
    task_id: int
    operation_id: int
    ref: ConnectionRef
    credential_id: int
    credential_version: int
    subject: str
    endpoint_fingerprint: str
    remote_id: str | int | None
    state: str
    receipt: bytes | None = field(repr=False)
    observation: bytes | None = field(repr=False)
    version: int
    read_at: datetime | None
    error: str | None


@dataclass(frozen=True)
class Binding:
    endpoint: str
    credential_id: int
    credential_version: int
    shared: bool
    timeout: int
    tools: dict
    report: dict


@dataclass(frozen=True)
class Access:
    binding: Binding
    token: str | None = field(repr=False)


def missing():
    return Rejected(404, "job_not_found", "找不到此作业。请核对任务、空间和权限。")


def unavailable():
    return Rejected(403, "job_forbidden", "此作业的任务或连接授权已失效。")


def credential_required():
    return Rejected(
        409,
        "job_reauthorization_required",
        "请由连接所有者为原账号重新授权。若无法证明作业归属，请联系原服务核实。",
    )


def _verified_remote(job, data):
    return (
        data.get("operation_id") == str(job.operation_id)
        and type(data.get("id")) is type(job.remote_id)
        and data.get("id") == job.remote_id
    )


def load(db, scope, job_id):
    row = db.execute(
        """SELECT j.job_id,j.root_id,j.task_id,j.operation_id,j.ref,j.credential_id,
                  j.credential_version,j.subject,j.endpoint_fingerprint,j.remote_id,
                  j.state,j.receipt,j.observation,j.result_version,j.read_at,j.error
           FROM external_job j JOIN root_task r USING(scope_id,root_id,revision_no)
           WHERE (j.scope_id,j.job_id)=(%s,%s)""",
        (scope.scope_id, job_id),
    ).fetchone()
    if row is None:
        raise missing()
    return Job(*row[:4], ConnectionRef.model_validate(row[4]), *row[5:])


def _binding(db, scope, job):
    if (
        job.ref.origin not in {"personal", "shared"}
        or not db.execute("SELECT job_result_allowed(%s)", (job.job_id,)).fetchone()[0]
    ):
        raise unavailable()
    shared = job.ref.origin == "shared"
    row = db.execute(
        """SELECT draft,report FROM mcp_publication
           WHERE (org_id,workspace_id,connection_id,version)=(%s,%s,%s,%s)
             AND scope_id IS NOT DISTINCT FROM %s""",
        (
            scope.org_id,
            scope.workspace_id,
            int(job.ref.id),
            job.ref.version,
            None if shared else scope.scope_id,
        ),
    ).fetchone()
    if not row:
        raise unavailable()
    draft, report = row
    selected = next((item for item in draft["capabilities"] if item["tool"] == job.ref.tool), None)
    if (
        not selected
        or report["tools"][job.ref.tool]["fingerprint"] != job.ref.fingerprint
        or (draft["credential_id"], draft["credential_version"])
        != (job.credential_id, job.credential_version)
        or (report["subject"], report["endpoint_fingerprint"]) != (job.subject, job.endpoint_fingerprint)
    ):
        raise unavailable()
    try:
        if security.target(draft["endpoint"]).fingerprint != job.endpoint_fingerprint:
            raise unavailable()
    except security.SecurityError:
        raise unavailable() from None
    tools = {
        action: name
        for action in ("query", "read")
        if (name := selected.get(action)) and report["tools"][name]["read_only"]
    }
    if "query" not in tools:
        raise unavailable()
    return Binding(
        draft["endpoint"], job.credential_id, job.credential_version, shared, draft["timeout"], tools, report
    )


def _aad(scope, job, purpose, version=None):
    return json.dumps(["external-job", scope.scope_id, str(job.job_id), purpose, version])


def _access(db, scope, job):
    binding = _binding(db, scope, job)
    row = db.execute(
        """SELECT sealed,revoked_at IS NULL AND expires_at>clock_timestamp()
           FROM job_read_grant WHERE (scope_id,job_id)=(%s,%s)""",
        (scope.scope_id, job.job_id),
    ).fetchone()
    try:
        if row:
            if not row[1]:
                raise credential_required()
            return Access(binding, unseal(row[0], _aad(scope, job, "read-grant")))
        if (
            security.check(
                db,
                scope,
                binding.endpoint,
                binding.credential_id,
                binding.credential_version,
                shared=binding.shared,
            )
            != job.endpoint_fingerprint
        ):
            raise credential_required()
        return Access(binding, None)
    except (CredentialUnavailable, security.SecurityError):
        raise credential_required() from None


async def query(db, scope, job_id, *, authorize=lambda: None):
    with scoped(db, scope):
        job = load(db, scope, job_id)
        if job.state not in LIVE:
            raise Rejected(409, "job_not_running", "此作业已结束。")
        access = _access(db, scope, job)

    def recheck():
        with scoped(db, scope):
            current = load(db, scope, job_id)
            if current.state not in LIVE or _access(db, scope, current) != access:
                raise unavailable()
        authorize()

    data = await job_read.invoke(
        db,
        scope,
        access.binding,
        "query",
        {"operation_id": str(job.operation_id)},
        recheck,
        token=access.token,
    )
    try:
        return Status.from_reply(data, str(job.operation_id), job.remote_id)
    except ValueError:
        raise ResultUnknown("原服务没有确认此作业。") from None


def _result_job(db, scope, job_id):
    job = load(db, scope, job_id)
    access = _access(db, scope, job)
    if job.state != "succeeded":
        raise Rejected(409, "job_result_unavailable", "原服务尚未提供已核实的成功结果。")
    return job, access


def _sources(job):
    receipt = state.unpack(job.job_id, "receipt", job.receipt)
    observation = state.unpack(job.job_id, "observation", job.observation)
    return receipt, observation


def _download_args(job, binding, receipt, observation):
    tool = binding.tools.get("read")
    if not tool:
        raise Rejected(409, "job_result_unavailable", "原服务没有提供内联结果或可验证的下载工具。")
    fields = binding.report["tools"][tool]["parameters"].get("properties", {})
    retained = {}
    for original in (receipt, observation):
        mapped = original.get("download_args", {})
        if not isinstance(mapped, dict):
            raise ResultUnknown("原服务返回了无效的下载参数。")
        retained.update({key: original[key] for key in fields.keys() & original.keys()})
        retained.update({key: mapped[key] for key in fields.keys() & mapped.keys()})
    retained.update(
        {
            name: value
            for name, value in {
                "operation_id": str(job.operation_id),
                "id": job.remote_id,
            }.items()
            if name in fields
        }
    )
    return retained


async def _fetch(db, scope, job, access):
    receipt, observation = _sources(job)
    if "result" in observation or "result" in receipt:
        return observation["result"] if "result" in observation else receipt["result"]
    args = _download_args(job, access.binding, receipt, observation)

    def recheck():
        with scoped(db, scope):
            current, permission = _result_job(db, scope, job.job_id)
            if current.version != job.version or permission != access:
                raise unavailable()

    data = await job_read.invoke(
        db,
        scope,
        access.binding,
        "read",
        args,
        recheck,
        token=access.token,
    )
    if _verified_remote(job, data) and data.get("state") == "succeeded":
        if "result" in data:
            return data["result"]
        schema = access.binding.report["tools"][access.binding.tools["read"]]["result"]
        if schema is not None:
            fields = data.keys() & schema.get("properties", {}).keys() - {"operation_id", "id", "state"}
            if fields:
                return {key: data[key] for key in fields}
    raise ResultUnknown("原服务没有返回匹配此作业的结果。")


@asynccontextmanager
async def _cache_lock(db, scope, job):
    lock = f"job-result:{scope.scope_id}:{job.job_id}:{job.version}"
    deadline = asyncio.get_running_loop().time() + 10
    while not db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (lock,)).fetchone()[0]:
        if asyncio.get_running_loop().time() >= deadline:
            raise Rejected(409, "job_result_busy", "正在读取此版本，请稍后重试。")
        await asyncio.sleep(0.05)
    try:
        yield
    finally:
        db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (lock,))


def _cached(db, scope, job):
    return db.execute(
        """SELECT sealed FROM job_result_cache WHERE (scope_id,job_id,version)=(%s,%s,%s)""",
        (scope.scope_id, job.job_id, job.version),
    ).fetchone()


def _open_cache(row, binding):
    return unseal(row[0], binding)[1:]


async def _text(db, scope, job_id, *, cursor=None, prefetch_only=False):
    with scoped(db, scope):
        job, access = _result_job(db, scope, job_id)
        offset = _offset(cursor, scope, job)
        cache_binding = _aad(scope, job, "result", job.version)
        row = _cached(db, scope, job)
        if row:
            return job, _open_cache(row, cache_binding), offset
        if offset:
            raise _bad_cursor()
        if prefetch_only and not _expiring(job):
            return None

    async with _cache_lock(db, scope, job):
        with scoped(db, scope):
            current, permission = _result_job(db, scope, job_id)
            if current.version != job.version or permission != access:
                raise unavailable()
            row = _cached(db, scope, job)
            if row:
                return current, _open_cache(row, cache_binding), offset
        result = await _fetch(db, scope, job, access)
        payload(result, job_read.LIMIT)
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, sort_keys=True)
        with scoped(db, scope):
            current, permission = _result_job(db, scope, job_id)
            if current.version != job.version or permission != access:
                raise unavailable()
            db.execute(
                """INSERT INTO job_result_cache(scope_id,job_id,version,sealed)
                   VALUES(%s,%s,%s,%s)""",
                (scope.scope_id, job_id, job.version, seal(":" + text, cache_binding)),
            )
        return job, text, offset


def _bad_cursor():
    return Rejected(422, "invalid_job_cursor", "此分页位置已失效，请从当前作业的第一页重新读取。")


def _offset(cursor, scope, job):
    if cursor is None:
        return 0
    try:
        data = urlsafe_b64decode(cursor.encode("ascii"))
        if urlsafe_b64encode(data).decode("ascii") != cursor:
            raise ValueError
        offset = int(unseal(data, _aad(scope, job, "cursor", job.version)))
        if offset <= 0 or offset % PAGE_SIZE:
            raise ValueError
        return offset
    except (ValueError, binascii.Error, CredentialUnavailable):
        raise _bad_cursor() from None


def _expiring(job):
    receipt, observation = _sources(job)
    expires_at = observation.get("expires_at", receipt.get("expires_at"))
    if not isinstance(expires_at, str):
        return False
    try:
        at = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    return at.tzinfo is not None and at <= datetime.now(timezone.utc) + PREFETCH_WINDOW


async def prefetch(db, scope, job_id):
    """Warm the encrypted cache near remote expiry without marking the result read."""
    try:
        return await _text(db, scope, job_id, prefetch_only=True) is not None
    except (CapabilityDenied, ResultUnknown, ToolFailed, Rejected, CredentialUnavailable, ValueError):
        return False


async def read(db, scope, job_id, *, cursor=None):
    try:
        job, text, offset = await _text(db, scope, job_id, cursor=cursor)
    except security.SecurityError:
        raise credential_required() from None
    except (CapabilityDenied, ResultUnknown, ToolFailed, CredentialUnavailable, ValueError):
        raise Rejected(409, "job_read_failed", "本次读取失败。请重试读取或联系原服务核实。") from None
    if offset and offset >= len(text):
        raise _bad_cursor()
    end = min(len(text), offset + PAGE_SIZE)
    next_cursor = None
    with scoped(db, scope):
        current, _ = _result_job(db, scope, job_id)
        if current.version != job.version:
            raise _bad_cursor()
        if end < len(text):
            next_cursor = urlsafe_b64encode(seal(str(end), _aad(scope, job, "cursor", job.version))).decode(
                "ascii"
            )
        else:
            db.execute(
                """UPDATE job_result_cache SET read_at=coalesce(read_at,clock_timestamp())
                   WHERE (scope_id,job_id,version)=(%s,%s,%s)""",
                (scope.scope_id, job_id, job.version),
            )
            db.execute(
                """UPDATE external_job SET read_at=coalesce(read_at,clock_timestamp())
                   WHERE (scope_id,job_id,result_version)=(%s,%s,%s)""",
                (scope.scope_id, job_id, job.version),
            )
    return {"version": job.version, "text": text[offset:end], "next_cursor": next_cursor}


def _grant_target(db, manager, job_id):
    with scoped(db, manager):
        row = db.execute("SELECT * FROM job_grant_target(%s)", (job_id,)).fetchone()
    if row is None:
        raise Rejected(403, "job_authorization_forbidden", "个人连接由本人授权，共享连接需由空间管理员授权。")
    return Scope(*row)


async def reauthorize(db, manager, job_id, token, *, authorize=lambda: None):
    scope = _grant_target(db, manager, job_id)
    with scoped(db, scope):
        job = load(db, scope, job_id)
        binding = _binding(db, scope, job)
        if job.remote_id is None or job.state not in LIVE | {"succeeded"}:
            raise unavailable()
        previous = db.execute(
            "SELECT sealed,expires_at,revoked_at FROM job_read_grant WHERE (scope_id,job_id)=(%s,%s)",
            (scope.scope_id, job_id),
        ).fetchone()

    def recheck():
        authorize()
        if _grant_target(db, manager, job_id) != scope:
            raise unavailable()
        with scoped(db, scope):
            current = load(db, scope, job_id)
            if _binding(db, scope, current) != binding or current.state not in LIVE | {"succeeded"}:
                raise unavailable()

    try:
        async with verification(db, job.ref.id):
            data = await job_read.invoke(
                db,
                scope,
                binding,
                "query",
                {"operation_id": str(job.operation_id)},
                recheck,
                token=token,
            )
    except (CapabilityDenied, ResultUnknown, ToolFailed, security.SecurityError):
        raise credential_required() from None
    try:
        Status.from_reply(data, str(job.operation_id), job.remote_id)
    except ValueError:
        raise credential_required() from None
    recheck()
    with scoped(db, scope):
        if _binding(db, scope, load(db, scope, job_id)) != binding:
            raise unavailable()
        changed = db.execute(
            """INSERT INTO job_read_grant(scope_id,job_id,sealed,expires_at)
               VALUES(%s,%s,%s,clock_timestamp()+make_interval(mins=>%s))
               ON CONFLICT (scope_id,job_id) DO UPDATE
                   SET sealed=excluded.sealed,expires_at=excluded.expires_at,revoked_at=NULL
                   WHERE (job_read_grant.sealed,job_read_grant.expires_at,job_read_grant.revoked_at)
                         IS NOT DISTINCT FROM (%s::bytea,%s::timestamptz,%s::timestamptz)
               RETURNING job_id""",
            (
                scope.scope_id,
                job_id,
                seal(token, _aad(scope, job, "read-grant")),
                GRANT_MINUTES,
                *(previous or (None, None, None)),
            ),
        ).fetchone()
        if changed is None:
            raise Rejected(409, "job_authorization_changed", "授权已变化，请刷新后重试。")


def revoke(db, manager, job_id):
    scope = _grant_target(db, manager, job_id)
    with scoped(db, scope):
        db.execute(
            """UPDATE job_read_grant SET revoked_at=clock_timestamp()
               WHERE (scope_id,job_id)=(%s,%s) AND revoked_at IS NULL""",
            (scope.scope_id, job_id),
        )


from .routes import routes as routes

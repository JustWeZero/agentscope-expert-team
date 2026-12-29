"""Inspect only a pending MCP operation. Verification cannot grant a new submission."""

from contextlib import contextmanager
from dataclasses import dataclass
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Path, Request, Response
from app.connectors.a2a import operations as remote
from pydantic import TypeAdapter

from app.connectors import capabilities, catalog, security
from app.identity import Rejected
from app.operations import reconcile
from app.storage import scoped
from contracts.agents import ConnectionRef
from contracts.tasks import Id, Verification, Version, Wire
from contracts.tools.mcp import payload


class Check(Wire):
    revision_no: Version


@dataclass(frozen=True)
class Trace:
    task_id: str
    conversation_id: str
    revision_no: int
    resource_id: str
    version: int
    ref: ConnectionRef
    credential_id: int
    credential_version: int
    subject: str
    endpoint_fingerprint: str
    sources: dict
    stop_marked: bool

    def public(self):
        return dict(
            task_id=self.task_id, conversation_id=self.conversation_id, revision_no=self.revision_no,
            resource_id=self.resource_id, expert_version=self.version, connection_id=self.ref.id,
            connection_version=self.ref.version, subject=self.subject, tool=self.ref.tool,
            credential_version=self.credential_version, sources=self.sources, stop_marked=self.stop_marked,
        )


def _trace(db, sid, root, oid):
    row = db.execute(
        """SELECT h.task_id::text,h.conversation_id::text,h.revision_no,h.resource_id::text,h.version,
                  h.ref,h.credential_id,h.credential_version,h.subject,h.endpoint_fingerprint,h.sources,
                  h.stop_marked_at IS NOT NULL,r.revision_no
           FROM mcp_trace h
           JOIN task t USING(scope_id,task_id,root_id,revision_no,resource_id,version)
           JOIN root_task r USING(scope_id,root_id,conversation_id)
           JOIN mcp_expert e ON (e.scope_id,e.resource_id,e.version,e.ref)=(h.scope_id,h.resource_id,h.version,h.ref)
           WHERE (h.scope_id,h.root_id,h.operation_id)=(%s,%s,%s)""", (sid, root, oid),
    ).fetchone()
    if not row:
        return None
    if row[2] != row[-1]:
        raise Rejected(409, "stale_revision", "目标已修订，请核对原任务和操作号。")
    return Trace(*row[:5], ConnectionRef.model_validate(row[5]), *row[6:-1])


def _managed_job(db, key):
    return db.execute(
        "SELECT 1 FROM external_job WHERE (scope_id,root_id,operation_id)=(%s,%s,%s)", key
    ).fetchone() is not None


def _pending(db, key, revision):
    if _managed_job(db, key):
        raise Rejected(409, "job_managed", "该操作已由作业跟踪，请在任务卡查看进度。")
    current = reconcile.status(db, *key)
    trace = _trace(db, *key)
    if not trace or not current.queryable or not current.query_ref:
        raise Rejected(409, "not_queryable", "此操作没有获准的原号查询途径。")
    if trace.revision_no != revision:
        raise Rejected(409, "stale_revision", "目标已修订，请核对原任务和操作号。")
    if current.tracking != "active" or current.observation not in ("sending", "accepted", "unknown"):
        raise Rejected(409, "tracking_closed", "本地跟踪已结束，请刷新核实进度。")
    return trace


def _query_only(db, scope, trace):
    # A disabled publication can still identify a historical read. Never resolve its submit action.
    ref = trace.ref
    row = db.execute(
        """SELECT draft,report FROM mcp_publication
           WHERE (org_id,workspace_id,connection_id,version)=(%s,%s,%s,%s)
             AND scope_id IS NOT DISTINCT FROM %s""",
        (scope.org_id, scope.workspace_id, int(ref.id), ref.version,
         scope.scope_id if ref.origin == "personal" else None),
    ).fetchone()
    if not row:
        raise capabilities.CapabilityDenied()
    draft, report = row
    if (
        report["subject"] != trace.subject
        or report["endpoint_fingerprint"] != trace.endpoint_fingerprint
        or draft["credential_id"] != trace.credential_id
        or draft["credential_version"] != trace.credential_version
    ):
        raise capabilities.CapabilityDenied()
    return _query_cap(ref, draft, report)


def _query_cap(ref, draft, report):
    selected = next((cap for cap in draft["capabilities"] if cap["tool"] == ref.tool), None)
    if (
        not selected or not selected["query"]
        or ("card" not in report and not report["tools"][selected["query"]]["read_only"])
        or report["tools"][ref.tool]["fingerprint"] != ref.fingerprint
    ):
        raise capabilities.CapabilityDenied()
    return capabilities.Capability(
        ref, draft["endpoint"], draft["credential_id"], draft["credential_version"],
        draft["timeout"], (), {"query": selected["query"]}, report,
    )


async def _lookup(auth, scope, cap, operation_id, authorize, handle=None):
    if "card" in cap.report:
        return await remote.inspect(auth, scope, cap, handle, authorize)
    name, args = cap.prepare({}, action="query", operation_id=operation_id)
    authorized = False

    def authorize_query():
        nonlocal authorized
        authorize()
        authorized = True

    try:
        async with security.session(
            auth, scope, cap.endpoint, cap.credential_id, cap.credential_version,
            shared=cap.ref.origin == "shared", timeout=cap.timeout,
        ) as peer:
            cap.verify(await catalog.inspect_peer(peer))
            reply = await peer.call_tool(name, args, authorize=authorize_query)
    except security.SecurityError as exc:
        # HTTP errors can surface when the MCP session closes, after the status call.
        if authorized and exc.code == "mcp_unavailable":
            raise capabilities.ResultUnknown() from None
        raise
    data = cap.response(reply, action="query", operation_id=operation_id)
    state = data.get("state")
    if data.get("operation_id") != operation_id or state not in ("accepted", "succeeded", "failed", "remote_cancelled"):
        raise capabilities.ResultUnknown()
    receipt = None if state == "accepted" else uuid5(NAMESPACE_URL, payload(data, 65536).decode())
    return state, receipt


def _actions(db, key, revision):
    if _managed_job(db, key):
        return []
    return [name for name, in db.execute(
        """SELECT name FROM (VALUES ('read'),('stop')) AS choices(name)
           WHERE mcp_action_allowed(%s,%s,%s,%s,name)""", (*key, revision),
    )]


def _action_trace(db, key, revision, action):
    reconcile.status(db, *key)
    trace = _trace(db, *key)
    if not trace or trace.revision_no != revision:
        raise Rejected(409, "stale_revision", "请核对原任务、修订和操作号。")
    if action not in _actions(db, key, revision):
        raise Rejected(409, "action_unavailable", "当前状态或授权不允许此操作，请刷新核实进度。")
    return trace


def routes(connect, authenticate, *, trial=False):
    prefix = "/api/v1/trials/{trial_id}" if trial else "/api/v1"
    router = APIRouter(prefix=prefix + "/tasks/{root_id}/operations/{operation_id}")

    @contextmanager
    def domain(request, db, scope):
        with scoped(db, scope):
            if trial:
                try:
                    trial_id = TypeAdapter(Id).validate_python(request.path_params["trial_id"])
                except ValueError:
                    raise Rejected(422, "invalid_input", "请检查试跑标识。") from None
                db.execute("SELECT set_config('app.trial_id',%s,true)", (trial_id,))
            yield

    @contextmanager
    def access(request):
        if request.query_params:
            raise Rejected(422, "invalid_input", "请只使用原任务与操作号。")
        with connect() as auth, connect("TASK_DATABASE_URL") as db:
            scope = authenticate(auth, request).scope
            try:
                yield db, auth, scope
            except PermissionError:
                raise Rejected(403, "forbidden", "请检查当前空间与成员身份。") from None

    @router.get("/context")
    def context(request: Request, root_id: Id, operation_id: Id):
        with access(request) as (db, _, scope), domain(request, db, scope):
            key = (scope.scope_id, int(root_id), int(operation_id))
            reconcile.status(db, *key)
            trace = _trace(db, *key)
            if not trace:
                return None
            result = trace.public() | {"actions": _actions(db, key, trace.revision_no)}
            handle = remote.handle(db, key[2])
            if handle:
                result.update(protocol="A2A", remote_task=handle[0], remote_context=handle[1],
                              artifacts=[dict(ordinal=i, name=name, version=1) for i, name in db.execute(
                                  "SELECT ordinal,name FROM a2a_artifact WHERE operation_id=%s ORDER BY ordinal",
                                  (key[2],))])
                if not handle[0]:
                    result["actions"] = []
            return result

    @router.get("/artifacts/{ordinal}")
    def artifact(request: Request, root_id: Id, operation_id: Id, ordinal: int = Path(ge=1, le=2**31 - 1)):
        with access(request) as (db, auth, scope), domain(request, db, scope):
            key = (scope.scope_id, int(root_id), int(operation_id))
            trace = _trace(db, *key)
            if not trace or reconcile.status(db, *key).observation != "succeeded":
                raise Rejected(404, "not_found", "找不到已核实的产物。")
            with scoped(auth, scope):
                catalog.resolve(auth, scope, trace.ref)
            row = db.execute("SELECT content FROM a2a_artifact WHERE operation_id=%s AND ordinal=%s",
                             (key[2], ordinal)).fetchone()
            if not row:
                raise Rejected(404, "not_found", "找不到此版本。")
            return Response(row[0], media_type="application/octet-stream",
                            headers={"Cache-Control":"no-store","Content-Disposition":"attachment",
                                     "X-Content-Type-Options":"nosniff"})

    @router.post("/verify")
    async def verify(request: Request, root_id: Id, operation_id: Id, body: Check) -> Verification:
        with access(request) as (db, auth, scope):
            key = (scope.scope_id, int(root_id), int(operation_id))
            with domain(request, db, scope):
                trace = _pending(db, key, body.revision_no)
                handle = remote.handle(db, key[2])

            def authorize():
                if authenticate(auth, request).scope != scope:
                    raise Rejected(403, "forbidden", "当前账号或空间已变更。")
                with domain(request, db, scope):
                    if _pending(db, key, body.revision_no) != trace:
                        raise Rejected(409, "stale_revision", "原操作关联已变化，请重新核对。")

            try:
                with scoped(auth, scope):
                    cap = _query_only(auth, scope, trace)
                state, receipt = await _lookup(auth, scope, cap, operation_id, authorize, handle)
            except (security.SecurityError, capabilities.CapabilityDenied):
                raise Rejected(409, "verification_blocked",
                               "无法验证原身份、凭据或工具。请在原连接重新检测同一主体，或联系原服务核实。") from None
            except (capabilities.ToolFailed, capabilities.ResultUnknown):
                raise Rejected(409, "unconfirmed", "原服务未确认结果，已保留原记录。请勿重复提交。") from None
            with domain(request, db, scope):
                db.execute("SELECT observe_mcp_operation(%s,%s,%s,%s,%s,%s)", (*key, body.revision_no, state, receipt))
                return reconcile.status(db, *key)

    async def act(request, root_id, operation_id, body, action):
        with access(request) as (db, auth, scope):
            key = (scope.scope_id, int(root_id), int(operation_id))
            revision = body.revision_no
            with domain(request, db, scope):
                trace = _action_trace(db, key, revision, action)
                handle = remote.handle(db, key[2])

            def authorize():
                if authenticate(auth, request).scope != scope:
                    raise Rejected(403, "forbidden", "当前账号或空间已变更。")
                with domain(request, db, scope):
                    if _action_trace(db, key, revision, action) != trace:
                        raise Rejected(409, "stale_revision", "原操作关联已变化，请重新核对。")
                    if action == "stop" and not db.execute(
                        "SELECT mark_mcp_stop(%s,%s,%s,%s)", (*key, revision),
                    ).fetchone()[0]:
                        raise Rejected(409, "action_unavailable", "无法取得停止权限，请勿重复提交。")

            try:
                if handle and action == "stop":
                    with scoped(auth, scope):
                        cap = capabilities.resolve(auth, scope, trace.ref)
                    state, receipt = await remote.inspect(auth, scope, cap, handle, authorize, cancel=True)
                    if receipt:
                        with domain(request, db, scope):
                            db.execute("SELECT observe_mcp_operation(%s,%s,%s,%s,%s,%s)",
                                       (*key, revision, state, receipt))
                    return {"operation_id": operation_id, "requested": True}
                result = await capabilities.invoke(
                    auth, scope, trace.ref, {}, action=action, operation_id=operation_id, authorize=authorize,
                )
                if action == "stop":
                    return {"operation_id": operation_id, "requested": True}
                if result.get("state") != "succeeded":
                    raise capabilities.ResultUnknown()
                authorize()
                return {"operation_id": operation_id, "result": result}
            except (security.SecurityError, capabilities.CapabilityDenied):
                raise Rejected(409, "action_unavailable", "原服务、凭据或授权已变化，请重新核对。") from None
            except capabilities.ToolFailed:
                raise Rejected(409, "action_refused", "原服务拒绝了本次请求，原操作状态未改变。") from None
            except capabilities.ResultUnknown:
                raise Rejected(409, "unconfirmed", "没有收到匹配的回执，请按原号核实。请勿重复提交。") from None

    @router.post("/read")
    async def read(request: Request, root_id: Id, operation_id: Id, body: Check):
        return await act(request, root_id, operation_id, body, "read")

    @router.post("/remote-stop")
    async def stop(request: Request, root_id: Id, operation_id: Id, body: Check):
        return await act(request, root_id, operation_id, body, "stop")

    return router

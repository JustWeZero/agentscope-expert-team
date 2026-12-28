"""Map a current P1-22 package tool to one read-only expert capability."""

from dataclasses import dataclass, field

from fastapi import APIRouter, Request
from psycopg.types.json import Jsonb

from app.access import audit
from app.connectors import capabilities, catalog, security
from app.connectors.capabilities import Capability, CapabilityDenied, ResultUnknown
from app.gateway import variables
from app.gateway.mcp import _project
from app.identity import Rejected
from app.skills.packages import Manifest, Tool
from app.storage import scoped
from contracts.agents import ConnectionRef, Option, PackageSource, ResourceRef
from contracts.tools.mcp import ToolSpec


@dataclass(frozen=True)
class Source:
    package_source: PackageSource
    tool: Tool
    site: security.network.Target
    variable_id: int | None = None
    version: int | None = None
    token: str | None = field(default=None, repr=False)

    def verify(self, report):
        spec = self.tool.spec
        live = report["tools"].get(spec.name)
        if (
            not live or not live["read_only"] or not report["subject"]
            or report["endpoint_fingerprint"] != self.site.fingerprint
            or ToolSpec(name=spec.name, description=live["description"], parameters=live["parameters"]) != spec
        ):
            raise CapabilityDenied("个人工具已变化，请刷新并重新发布能力包。")


def _source(db, scope, source_id, version, *, decrypt=True):
    row = db.execute(
        """SELECT o.name,o.fingerprint,r.manifest,r.package_id,r.version,p.publisher_scope_id IS NOT NULL
           FROM agent_mcp_operations o
           JOIN capability_release r USING(package_id,version)
           JOIN capability_package p USING(scope_id,package_id)
           WHERE (r.scope_id,o.source_id,o.source_version)=(%s,%s,%s)""",
        (scope.scope_id, source_id, version),
    ).fetchone()
    if not row:
        raise CapabilityDenied("个人工具不可用。")
    name, fingerprint, manifest, package_id, release, shared = row
    package = Manifest.model_validate(manifest)
    tool = next((item for item in package.tools if item.spec.name == name), None)
    if not tool or tool.spec.fingerprint() != fingerprint:
        raise CapabilityDenied("个人工具指纹已变化。")
    package_source = PackageSource(
        origin="shared" if shared else "personal", workspace_id=str(scope.workspace_id),
        package_id=str(package_id), package_name=package.name, version=release, tool=name,
    )
    try:
        site = security.target(package.endpoint)
        if not package.credential_variable:
            return Source(package_source, tool, site)
        if decrypt:
            token, variable_id, revision = variables.for_mcp(db, scope, package.credential_variable, site.url.host)
            return Source(package_source, tool, site, variable_id, revision, token)
        variables.bind(db, scope)
        grant = db.execute(
            """SELECT v.variable_id,v.version FROM (
                   SELECT variable_id,version FROM runtime_variable
                   WHERE org_id=%s AND name=%s AND (owner_id IS NULL OR (owner_id=%s AND workspace_id=%s))
                   ORDER BY owner_id NULLS LAST LIMIT 1
               ) v JOIN runtime_variable_grant g USING(variable_id)
               WHERE g.workspace_id=%s AND g.host=%s""",
            (scope.org_id, package.credential_variable, scope.principal_id, scope.workspace_id,
             scope.workspace_id, variables.host_name(site.url.host)),
        ).fetchone()
        if not grant:
            raise CapabilityDenied("未授权当前服务使用个人工具凭据。")
        return Source(package_source, tool, site, *grant)
    except (security.SecurityError, variables.VariableDenied):
        raise CapabilityDenied("个人工具的端点或凭据不可用。") from None


def _ref(pin, version, tool, report):
    return ConnectionRef(origin="package", id=str(pin), version=version, tool=tool,
                         fingerprint=report["tools"][tool]["fingerprint"])


def _option(ref, source, report):
    return Option[ConnectionRef](
        ref=ref, label=source.package_source.expert_label, kind="external",
        package_source=source.package_source,
        tool_names=[ref.tool], capabilities=["invoke"], recipients=[report["subject"]],
        external_targets=[str(source.site.url)],
    )


def _latest(db, scope, source_id, version):
    return db.execute(
        """SELECT pin_id,report,variable_id,variable_version FROM mcp_package_pin
           WHERE (scope_id,source_id,source_version)=(%s,%s,%s) ORDER BY pin_id DESC LIMIT 1""",
        (scope.scope_id, source_id, version),
    ).fetchone()


def _pin(db, user, ref, source, report):
    scope = user.scope
    key = (scope.scope_id, int(ref.id), ref.version)
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (f"mcp-package:{key}",))
    if source != _source(db, scope, int(ref.id), ref.version):
        raise CapabilityDenied("个人工具或凭据已变化。")
    latest = _latest(db, scope, int(ref.id), ref.version)
    if latest and latest[1:] == (report, source.variable_id, source.version):
        pin = latest[0]
    else:
        pin, = db.execute(
            """INSERT INTO mcp_package_pin(scope_id,source_id,source_version,tool,report,variable_id,variable_version)
               VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING pin_id""",
            (*key, source.tool.spec.name, Jsonb(report), source.variable_id, source.version),
        ).fetchone()
        audit(db, user, "api", "mcp.map", True, pin, ref.version)
    return _option(_ref(pin, ref.version, source.tool.spec.name, report), source, report)


def routes(connect, current_identity):
    router = APIRouter(prefix="/api/v1/mcp-tools")

    @router.post("/map")
    async def map_tool(request: Request, body: ResourceRef):
        if body.origin != "personal" or not body.version:
            raise Rejected(422, "invalid_source", "请选择已发布的个人工具版本。")
        try:
            with connect() as db, db.transaction():
                scope = current_identity(db, request).scope
                db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope.scope_id),))
                source = _source(db, scope, int(body.id), body.version)
            async with security.network.connect(source.site, source.token) as peer:
                report = await catalog.inspect_peer(peer)
                source.verify(report)
            with connect() as db, db.transaction():
                user = current_identity(db, request)
                if user.scope != scope:
                    raise CapabilityDenied("当前账号或工作空间已变化。")
                db.execute("SELECT set_config('app.scope_id',%s,true)", (str(scope.scope_id),))
                return _pin(db, user, body, source, report)
        except CapabilityDenied as error:
            raise Rejected(409, "source_changed", str(error)) from None

    return router


def _binding(db, scope, source_id, version, pin, *, decrypt=False):
    source = _source(db, scope, source_id, version, decrypt=decrypt)
    latest = _latest(db, scope, source_id, version)
    if not latest or latest[0] != pin or latest[2:] != (source.variable_id, source.version):
        raise CapabilityDenied("工具绑定已失效，请重新检测。")
    report = latest[1]
    source.verify(report)
    ref = _ref(pin, version, source.tool.spec.name, report)
    return source, report, ref


def options(db, scope):
    rows = db.execute(
        """SELECT source_id,source_version,max(pin_id) FROM mcp_package_pin
           WHERE scope_id=%s GROUP BY source_id,source_version ORDER BY 3 DESC""",
        (scope.scope_id,),
    ).fetchall()
    result = []
    for row in rows:
        try:
            source, report, ref = _binding(db, scope, *row)
        except CapabilityDenied:
            continue
        result.append(_option(ref, source, report))
    return result


def _package(db, scope, ref, *, decrypt=False):
    row = db.execute(
        """SELECT source_id FROM mcp_package_pin
           WHERE (scope_id,pin_id,source_version,tool)=(%s,%s,%s,%s)""",
        (scope.scope_id, int(ref.id), ref.version, ref.tool),
    ).fetchone()
    if not row:
        raise CapabilityDenied("个人工具版本不可用。")
    source, report, expected = _binding(db, scope, row[0], ref.version, int(ref.id), decrypt=decrypt)
    if ref != expected:
        raise CapabilityDenied("个人工具指纹已变化。")
    fields = source.tool.spec.parameters.get("properties", {}).keys() - {"operation_id"}
    cap = Capability(
        ref, str(source.site.url), source.variable_id, source.version, 10,
        tuple(sorted(fields)), {"submit": ref.tool}, report,
        package_source=source.package_source,
    )
    return cap, source


def resolve(db, scope, ref, *, for_shared=False, read_only=False):
    if ref.origin != "package":
        return capabilities.resolve(db, scope, ref, for_shared=for_shared, read_only=read_only)
    if for_shared:
        raise CapabilityDenied("个人能力包不可用于空间定义。")
    return _package(db, scope, ref)[0]


async def invoke(db, scope, ref, arguments, *, authorize, action="submit", read_only=False,
                 operation_id=None, files=()):
    if ref.origin != "package":
        return await capabilities.invoke(
            db, scope, ref, arguments, authorize=authorize, action=action, read_only=read_only,
            operation_id=operation_id, files=files,
        )
    with scoped(db, scope):
        cap, source = _package(db, scope, ref, decrypt=True)
    name, args = cap.prepare(arguments, action=action, files=files)
    sent = False

    def recheck():
        with scoped(db, scope):
            if (cap, source) != _package(db, scope, ref, decrypt=True):
                raise CapabilityDenied("个人工具或凭据已变更。")

    def admit():
        nonlocal sent
        if authorize() is not None:
            raise CapabilityDenied("无法确认本次授权。")
        sent = True

    try:
        async with security.network.connect(source.site, source.token) as remote:
            peer = security.Session(remote, recheck)
            try:
                cap.verify(await catalog.inspect_peer(peer))
            except Rejected:
                raise CapabilityDenied("不能核实服务身份或工具声明。") from None
            reply = await peer.call_tool(name, args, authorize=admit)
    except security.SecurityError:
        if sent:
            raise ResultUnknown("未收到有效回执。") from None
        raise CapabilityDenied("个人工具不可用。") from None
    cap.response(reply)
    projected = _project(reply, source.tool.fields, source.token)
    if "value" not in projected:
        raise ResultUnknown("工具未返回已授权的结构化结果。")
    return projected["value"]

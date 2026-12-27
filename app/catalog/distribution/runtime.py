"""Open the source model only for an active, exact delegated expert."""

from hashlib import sha256

from app.identity import Rejected
from app.models import releases
from app.storage import Scope
from contracts.agents import AgentContent
from contracts.models import Blocked


def source_scope(row):
    return Scope(
        row["scope_id"], row["org_id"], row["workspace_id"], row["principal_id"]
    )


def gateway_for(cursor, scope, message, default):
    if not cursor.execute(
        "SELECT to_regclass('public.received_preset') AS table_name"
    ).fetchone()["table_name"]:
        return default
    row = cursor.execute(
        """SELECT m.*,d.org_id,d.workspace_id,d.principal_id
           FROM received_preset d
           LEFT JOIN bound_preset_model(%s) m
             ON (m.scope_id,m.route_ref)=(d.source_scope,d.route_ref)
           WHERE (d.scope_id,d.resource_id,d.version)=(%s,%s,%s)""",
        (
            message.binding_ref,
            scope.scope_id,
            int(message.resource_id),
            message.version,
        ),
    ).fetchone()
    if row is None:
        return default
    if not row["scope_id"]:
        raise Blocked("binding_revoked")
    try:
        gateway, _ = releases.connection(row, source_scope(row))
    except Rejected:
        raise Blocked("configuration_changed") from None
    gateway.audit = getattr(default, "audit", None)
    return gateway


def load(db, scope, expert, broker, fingerprint, digest):
    from app.catalog.releases.bindings import _expert
    from app.tools import native

    row = db.execute(
        """SELECT source_scope,org_id,workspace_id,principal_id,route_ref,definition
           FROM received_preset WHERE (scope_id,resource_id,version,model_id)=(%s,%s,%s,%s)
           AND available AND kind='native'""",
        (scope.scope_id, expert.resource_id, expert.version, expert.model_id),
    ).fetchone()
    if not row:
        raise Blocked("binding_revoked")
    *source, ref, content = row
    definition = AgentContent.model_validate_json(content)
    restored = _expert(
        definition,
        sha256(content.encode()).digest(),
        expert.resource_id,
        expert.version,
        expert.binding_ref,
        expert.model_id,
        expert.model_version,
    )
    if restored.digest(fingerprint) != digest or {
        t.name for t in definition.tools
    } != set(native.visible(db, scope, restored)):
        raise Blocked("definition_changed")
    return restored, broker.resolve(Scope(*source), ref, fingerprint)

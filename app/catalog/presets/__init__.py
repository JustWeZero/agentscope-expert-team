"""Resolve an exact expert version while preserving existing deployment signatures."""

import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID, uuid4

from app.models.broker import PATHS, Broker, Connection
from app.storage import Scope, scoped
from contracts.models import Blocked
from contracts.tasks import ExecutionMessage

NAME = "简答专家"
SYSTEM = "Answer the user's question concisely. If unsure, say so."


@dataclass(frozen=True)
class Expert:
    resource_id: int
    version: int
    binding_ref: UUID
    model_id: int
    model_version: int
    name: str = NAME
    instructions: str = SYSTEM
    responsibilities: str = ""
    input_description: str = ""
    output_description: str = ""
    max_output_tokens: int | None = None
    definition_hash: bytes | None = None

    def digest(self, fingerprint: bytes):
        if self.definition_hash is not None:
            return sha256(self.definition_hash + fingerprint).digest()
        parts = [
            self.name,
            self.instructions,
            self.model_id,
            self.model_version,
            fingerprint.hex(),
        ]
        return sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


def publish(
    db,
    actor: Scope,
    broker: Broker,
    route: Connection,
    *,
    name: str = NAME,
    context_limit: int | None = None,
    tools=(),
    native_tools=(),
) -> Expert:
    """Deployment-only entry. actor is the authenticated administrator, not task input."""
    target = route.scope
    signature = broker.signature(route)
    broker.resolve(target, route.ref, signature)
    with scoped(db, actor):
        if (
            actor.org_id != target.org_id
            or not db.execute(
                """SELECT 1 FROM principal WHERE org_id=%s AND principal_id=%s AND is_owner FOR SHARE""",
                (actor.org_id, actor.principal_id),
            ).fetchone()
        ):
            raise PermissionError
        if not db.execute(
            """SELECT 1 FROM membership WHERE scope_id=%s AND org_id=%s AND workspace_id=%s
                AND principal_id=%s AND enabled FOR SHARE""",
            (target.scope_id, target.org_id, target.workspace_id, target.principal_id),
        ).fetchone():
            raise PermissionError
        sid = target.scope_id

        def resource(kind, label):
            db.execute(
                "INSERT INTO resource(scope_id,kind,name) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (sid, kind, label),
            )
            rid = db.execute(
                """SELECT resource_id FROM resource WHERE scope_id=%s AND kind=%s AND name=%s FOR UPDATE""",
                (sid, kind, label),
            ).fetchone()[0]
            version = db.execute(
                "SELECT coalesce(max(version),0)+1 FROM resource_version WHERE scope_id=%s AND resource_id=%s",
                (sid, rid),
            ).fetchone()[0]
            return rid, version

        model, model_version = resource("model", str(route.ref))
        rid, version = resource("agent", name)
        expert = Expert(rid, version, uuid4(), model, model_version, name)
        db.execute(
            """INSERT INTO resource_version(scope_id,resource_id,version,content_hash,binding_ref)
            VALUES(%s,%s,%s,%s,%s),(%s,%s,%s,%s,%s)""",
            (
                sid,
                model,
                model_version,
                signature,
                route.ref,
                sid,
                rid,
                version,
                expert.digest(signature),
                expert.binding_ref,
            ),
        )
        if route.mode == "live" and db.execute(
            "SELECT to_regclass('public.deployment_model_service') IS NOT NULL"
        ).fetchone()[0]:
            from app.models.disclosure import service_name

            label = service_name(
                route.provider, route.model, base=route.endpoint.removesuffix(PATHS[route.protocol])
            )
            if label:
                db.execute(
                    "INSERT INTO deployment_model_service VALUES (%s,%s,%s,%s)",
                    (sid, model, model_version, label),
                )
        db.execute(
            """INSERT INTO model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode,context_limit)
           VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                sid,
                rid,
                version,
                expert.binding_ref,
                model,
                model_version,
                route.mode,
                context_limit,
            ),
        )
        if tools:
            from app.tools import bind

            if not context_limit:
                raise ValueError("tools require a known model window")
            bind(db, sid, expert, tools)
        if native_tools:
            from app.tools import native

            if not context_limit:
                raise ValueError("native tools require a known model window")
            native.bind(db, sid, expert, native_tools)
        return expert


def load(
    db, scope: Scope, message: ExecutionMessage, broker: Broker
) -> tuple[Expert, Connection]:
    """Inside an authorized execution transaction. Lock both immutable releases and grant."""
    row = db.execute(
        """
       SELECT b.model_id,b.model_version,coalesce(b.revoked_at,e.revoked_at),b.mode,
              m.revoked_at,m.binding_ref,m.content_hash,e.content_hash,a.name
       FROM model_binding b JOIN resource_version e USING(scope_id,resource_id,version,binding_ref)
       JOIN resource a ON (a.scope_id,a.resource_id)=(b.scope_id,b.resource_id) AND a.kind='agent'
       JOIN resource_version m ON (m.scope_id,m.resource_id,m.version)=(b.scope_id,b.model_id,b.model_version)
       JOIN resource r ON (r.scope_id,r.resource_id)=(m.scope_id,m.resource_id)
       WHERE b.scope_id=%s AND b.resource_id=%s AND b.version=%s AND b.binding_ref=%s AND r.kind='model'
       FOR SHARE OF b,m,e""",
        (
            scope.scope_id,
            int(message.resource_id),
            message.version,
            message.binding_ref,
        ),
    ).fetchone()
    if not row:
        raise Blocked("binding_invalid")
    model, version, revoked, mode, disabled, ref, fingerprint, digest, name = row
    if revoked:
        raise Blocked("binding_revoked")
    if disabled:
        raise Blocked("model_disabled")
    if mode != broker.mode:
        raise Blocked("mode_mismatch")
    expert = Expert(
        int(message.resource_id),
        message.version,
        message.binding_ref,
        model,
        version,
        name,
    )
    if expert.digest(fingerprint) != digest:
        if name.startswith("preset/agent/"):
            from app.catalog.distribution.runtime import load as load_preset

            return load_preset(db, scope, expert, broker, fingerprint, digest)
        if not name.startswith("catalog/"):
            raise Blocked("definition_changed")
        from app.catalog.releases.bindings import restore

        expert = restore(db, scope, expert)
        if expert.digest(fingerprint) != digest:
            raise Blocked("definition_changed")
    return expert, broker.resolve(scope, ref, fingerprint)

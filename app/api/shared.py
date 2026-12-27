"""Workspace-owned definitions, distinct from the caller's personal editor."""

import json
from contextlib import contextmanager
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from app.access import audit
from app.catalog import agents, shared
from app.catalog.releases.versions import Publish
from app.catalog.shared import editor
from app.identity import Rejected
from app.skills.packages import Skill
from contracts.agents import AgentContent, AgentKind, CreateAgent, DraftView
from contracts.tasks import Id

from .agents import CommandKey, ReleaseVersion, expected

PREFIX = "/api/v1/workspace/agent-definitions"


def routes(connect, current_identity):
    router = APIRouter(prefix=PREFIX)

    @contextmanager
    def session(request, manage=True):
        with connect() as db, db.transaction():
            user = current_identity(db, request)
            shared.require(db, user, manage)
            yield db, user

    def mutate(request, key, op, perform, *, aid=None, version=None, body=None):
        if len(request.headers.getlist("idempotency-key")) != 1:
            raise Rejected(422, "invalid_input", "请只传一个消息键。")
        payload = [
            op,
            aid,
            version,
            request.headers.getlist("if-match"),
            jsonable_encoder(body),
        ]
        signature = sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).digest()
        nonce = sha256(key.encode()).digest()
        with session(request) as (db, user):
            sid = user.scope.scope_id
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('space-agent-editor:'||%s::text,0))",
                (user.scope.workspace_id,),
            )
            saved = db.execute(
                "SELECT request_hash,response FROM space_agent_receipt WHERE (scope_id,key_hash)=(%s,%s)",
                (sid, nonce),
            ).fetchone()
            if saved:
                if saved[0] != signature:
                    raise Rejected(
                        409, "idempotency_conflict", "消息键已用于其他操作。"
                    )
                return saved[1]
            try:
                result = jsonable_encoder(perform(db, user))
            except UniqueViolation:
                raise Rejected(
                    409, "name_conflict", "本空间已有同名定义，请刷新后重试。"
                ) from None
            db.execute(
                "INSERT INTO space_agent_receipt VALUES(%s,%s,%s,%s)",
                (sid, nonce, signature, Jsonb(result)),
            )
            target = aid or result.get("id") or result.get("package_id")
            audit(
                db,
                user,
                "api",
                "space_agent." + op,
                True,
                int(target),
                version or result.get("version") or result.get("revision"),
            )
            return result

    def tagged(response, result):
        response.headers["ETag"] = agents.draft_etag(result["id"], result["revision"])
        return result

    @router.get("")
    def catalog(
        request: Request,
        q: str = Query("", max_length=80),
        kind: AgentKind | None = None,
        status: Literal["draft", "published", "disabled"] | None = None,
    ):
        with session(request, False) as (db, user):
            return shared.catalog(db, user, query=q, kind=kind, status=status)

    @router.post("", status_code=201)
    def create(
        request: Request, response: Response, body: CreateAgent, key: CommandKey
    ):
        result = mutate(
            request, key, "create", lambda db, u: editor.create(db, u, body), body=body
        )
        response.headers["Location"] = f"{PREFIX}/{result['id']}/draft"
        return result

    @router.post("/skills", status_code=201)
    def skill(request: Request, body: Skill, key: CommandKey):
        return mutate(
            request,
            key,
            "skill",
            lambda db, u: editor.add_skill(db, u, body),
            body=body,
        )

    @router.post("/skills/{package_id}/{version}/disable")
    def disable_skill(
        request: Request, package_id: Id, version: ReleaseVersion, key: CommandKey
    ):
        return mutate(
            request,
            key,
            "disable_skill",
            lambda db, u: editor.disable(db, int(package_id), version, skill=True),
            aid=package_id,
            version=version,
        )

    @router.get("/{agent_id}/draft")
    def draft(request: Request, response: Response, agent_id: Id) -> DraftView:
        with session(request) as (db, user):
            return tagged(
                response, editor.draft(db, user, int(agent_id)).model_dump(mode="json")
            )

    @router.put("/{agent_id}/draft")
    def save(
        request: Request,
        response: Response,
        agent_id: Id,
        body: AgentContent,
        key: CommandKey,
    ) -> DraftView:
        return tagged(
            response,
            mutate(
                request,
                key,
                "save",
                lambda db, u: editor.save(
                    db, u, int(agent_id), expected(request), body
                ),
                aid=agent_id,
                body=body,
            ),
        )

    @router.post("/{agent_id}/preview")
    def preview(request: Request, agent_id: Id):
        with session(request) as (db, user):
            return editor.preview(db, user, int(agent_id), expected(request))

    @router.get("/{agent_id}/releases")
    def history(request: Request, agent_id: Id):
        with session(request) as (db, user):
            return editor.history(db, user, int(agent_id))

    @router.get("/{agent_id}/releases/{version}")
    def detail(request: Request, agent_id: Id, version: ReleaseVersion):
        with session(request, False) as (db, _):
            return shared.member_view(db, int(agent_id), version)

    @router.post("/{agent_id}/releases")
    def publish(
        request: Request,
        response: Response,
        agent_id: Id,
        body: Publish,
        key: CommandKey,
    ) -> DraftView:
        return tagged(
            response,
            mutate(
                request,
                key,
                "publish",
                lambda db, u: editor.publish(
                    db, u, int(agent_id), expected(request), body
                ),
                aid=agent_id,
                body=body,
            ),
        )

    @router.post("/{agent_id}/releases/{version}/restore")
    def restore(
        request: Request,
        response: Response,
        agent_id: Id,
        version: ReleaseVersion,
        key: CommandKey,
    ) -> DraftView:
        return tagged(
            response,
            mutate(
                request,
                key,
                "restore",
                lambda db, u: editor.restore(
                    db, u, int(agent_id), version, expected(request)
                ),
                aid=agent_id,
                version=version,
            ),
        )

    @router.post("/{agent_id}/releases/{version}/disable")
    def disable(
        request: Request, agent_id: Id, version: ReleaseVersion, key: CommandKey
    ):
        return mutate(
            request,
            key,
            "disable",
            lambda db, u: editor.disable(db, int(agent_id), version),
            aid=agent_id,
            version=version,
        )

    return router

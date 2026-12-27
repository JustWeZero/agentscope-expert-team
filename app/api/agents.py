"""Session-bound agent catalog and optimistic draft writes."""

from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Header, Path, Request, Response

from app.catalog import agents
from app.catalog.releases import versions
from app.identity import Rejected
from contracts.agents import AgentContent, CreateAgent, DraftView
from contracts.tasks import Id, Key

PREFIX = "/api/v1/agents"
CommandKey = Annotated[Key, Header(alias="Idempotency-Key")]
ReleaseVersion = Annotated[int, Path(ge=1, le=2**31 - 1)]


def expected(request):
    match = request.headers.getlist("if-match")
    if not match:
        raise Rejected(428, "if_match_required", "请先刷新草稿。")
    if len(match) != 1:
        raise Rejected(422, "invalid_input", "请只传一个草稿版本。")
    return match[0]


def tagged(response, result):
    response.headers["ETag"] = agents.draft_etag(result.id, result.revision)
    return result


def load_options(db, user):
    from app.catalog.agents.options import list_options

    return list_options(db, user)


def load_published(db, user):
    from app.catalog.agents.options import list_published

    return list_published(db, user)


def routes(connect, require_session) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    @contextmanager
    def session(request):
        with connect() as db, db.transaction():
            user = require_session(db, request)
            db.execute(
                "SELECT set_config('app.scope_id',%s,true)", (str(user.scope.scope_id),)
            )
            yield db, user

    @router.get("")
    def catalog(request: Request):
        with session(request) as (db, user):
            return agents.catalog(db, user, load_options, load_published)

    @router.post("", status_code=201)
    def create(
        body: CreateAgent, key: CommandKey, request: Request, response: Response
    ):
        with session(request) as (db, user):
            if len(request.headers.getlist("idempotency-key")) != 1:
                raise Rejected(422, "invalid_input", "请只传一个消息键。")
            agent_id = agents.create(db, user, body, key, load_options)
        response.headers["Location"] = f"{PREFIX}/{agent_id}/draft"
        return {"id": agent_id}

    @router.get("/{agent_id}/draft")
    def draft(agent_id: Id, request: Request, response: Response) -> DraftView:
        with session(request) as (db, user):
            result = agents.draft(db, user, int(agent_id), load_options)
        return tagged(response, result)

    @router.put("/{agent_id}/draft")
    def save(
        agent_id: Id, body: AgentContent, request: Request, response: Response
    ) -> DraftView:
        with session(request) as (db, user):
            result = agents.save(
                db, user, int(agent_id), expected(request), body, load_options
            )
        return tagged(response, result)

    @router.post("/{agent_id}/preview")
    def preview(agent_id: Id, request: Request):
        with session(request) as (db, user):
            return versions.preview(db, user, int(agent_id), expected(request))

    @router.get("/{agent_id}/releases")
    def history(agent_id: Id, request: Request):
        with session(request) as (db, user):
            return versions.history(db, user, int(agent_id))

    @router.post("/{agent_id}/releases")
    def publish(
        agent_id: Id, body: versions.Publish, request: Request, response: Response
    ) -> DraftView:
        with session(request) as (db, user):
            result = versions.publish(db, user, int(agent_id), expected(request), body)
        return tagged(response, result)

    @router.post("/{agent_id}/releases/{version}/restore")
    def restore(
        agent_id: Id, version: ReleaseVersion, request: Request, response: Response
    ) -> DraftView:
        with session(request) as (db, user):
            result = versions.restore(
                db, user, int(agent_id), version, expected(request)
            )
        return tagged(response, result)

    @router.post("/{agent_id}/releases/{version}/disable")
    def disable(agent_id: Id, version: ReleaseVersion, request: Request):
        with session(request) as (db, user):
            return versions.disable(db, user, int(agent_id), version)

    return router

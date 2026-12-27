"""Manage scoped variable metadata and write-only values."""

from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import Field, field_validator

from app.credentials import CredentialUnavailable
from app.identity import Rejected
from app.sandbox import variables
from contracts.tasks import Id, Version, Wire


class Grant(Wire):
    workspace_id: Id
    host: str = Field(min_length=1, max_length=253)

    @field_validator("host")
    @classmethod
    def exact_host(cls, value: str) -> str:
        return variables.host_name(value)


class Value(Wire):
    value: str = Field(min_length=1, max_length=4096, repr=False)
    grants: list[Grant] = Field(min_length=1, max_length=32)

    def hosts(self) -> tuple[variables.HostGrant, ...]:
        return tuple(variables.HostGrant(int(g.workspace_id), g.host) for g in self.grants)


class Create(Value):
    scope: Literal["personal", "preset"]
    name: str = Field(pattern=variables.NAME)


class Rotate(Value):
    version: Version


def routes(connect, authenticate) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings/variables")

    @contextmanager
    def session(request):
        try:
            with connect() as db, db.transaction():
                user = authenticate(db, request)
                variables.bind(db, user.scope)
                yield db, user
        except CredentialUnavailable:
            raise Rejected(503, "credential_unavailable", "变量凭据暂不可用。") from None

    @router.get("")
    def list_variables(request: Request):
        with session(request) as (db, user):
            return variables.inventory(db, user)

    @router.post("", status_code=201)
    def add_variable(body: Create, request: Request):
        with session(request) as (db, user):
            return variables.create(
                db, user, body.name, body.value, body.hosts(), preset=body.scope == "preset",
            )

    @router.patch("/{variable_id}")
    def rotate_variable(variable_id: Id, body: Rotate, request: Request):
        with session(request) as (db, user):
            return variables.rotate(
                db, user, int(variable_id), body.version, body.value, body.hosts(),
            )

    @router.delete("/{variable_id}/grant", status_code=204)
    def revoke_grant(
        variable_id: Id, workspace_id: Id, version: int, request: Request,
        host: Annotated[str, Query(min_length=1, max_length=253)],
    ):
        try:
            grant = variables.HostGrant(int(workspace_id), host)
        except ValueError:
            raise Rejected(422, "invalid_grants", "请输入有效的主机名或 IP 地址。") from None
        with session(request) as (db, user):
            variables.revoke(db, user, int(variable_id), version, grant)

    @router.delete("/{variable_id}", status_code=204)
    def remove_variable(variable_id: Id, version: int, request: Request):
        with session(request) as (db, user):
            variables.delete(db, user, int(variable_id), version)

    return router

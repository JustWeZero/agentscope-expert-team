"""Credential operations run in scoped transactions. Sessions open outside them."""

import json
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp import types
from pydantic import SecretStr

from app.credentials import CredentialUnavailable, seal, unseal
from app.storage import Scope, scoped

from . import network
from .network import SecurityError, target


def _invalid():
    return SecurityError(403, "mcp_credential", "请检查凭据归属、版本与端点，重新绑定后再检测。")


def _token(value: str | SecretStr) -> str:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,4096}", value):
        raise _invalid()
    return value


@dataclass(frozen=True)
class Binding:
    org: int
    workspace: int
    owner: int | None
    credential_id: int
    version: int
    endpoint: str
    fingerprint: str

    def aad(self):
        return json.dumps([
            "mcp", self.org, self.workspace, self.owner, self.credential_id, self.version,
            self.endpoint, self.fingerprint,
        ], separators=(",", ":"))

    def insert(self, db, token):
        try:
            sealed = seal(_token(token), self.aad())
        except CredentialUnavailable:
            raise _invalid() from None
        db.execute(
            """INSERT INTO mcp_credential(
                org_id,workspace_id,owner_id,credential_id,version,endpoint,ca_digest,sealed)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (self.org, self.workspace, self.owner, self.credential_id, self.version,
             self.endpoint, self.fingerprint, sealed),
        )


def _owner(db, scope, shared, *, manage):
    owner = None if shared else scope.principal_id
    if not db.execute(
        "SELECT mcp_access(%s,%s,%s,%s) AND current_setting('app.scope_id',true)=%s",
        (scope.org_id, scope.workspace_id, owner, manage, str(scope.scope_id)),
    ).fetchone()[0]:
        raise _invalid()
    return owner


def store(db, scope: Scope, endpoint: str, token: str | SecretStr, *, shared=False) -> int:
    owner = _owner(db, scope, shared, manage=True)
    fingerprint = target(endpoint).fingerprint
    credential_id = db.execute("SELECT nextval('mcp_credential_credential_id_seq')").fetchone()[0]
    Binding(scope.org_id, scope.workspace_id, owner, credential_id, 1, endpoint, fingerprint).insert(db, token)
    return credential_id


def _read(db, scope, site, credential_id, version, shared, *, manage=False):
    owner = _owner(db, scope, shared, manage=manage)
    binding = Binding(scope.org_id, scope.workspace_id, owner, credential_id, version,
                      str(site.url), site.fingerprint)
    row = db.execute(
        """SELECT sealed FROM mcp_credential
           WHERE (org_id,workspace_id,credential_id,version,endpoint,ca_digest)=(%s,%s,%s,%s,%s,%s)
             AND owner_id IS NOT DISTINCT FROM %s AND revoked_at IS NULL""",
        (binding.org, binding.workspace, credential_id, version, binding.endpoint, binding.fingerprint, owner),
    ).fetchone()
    if not row:
        raise _invalid()
    try:
        return binding, SecretStr(unseal(row[0], binding.aad()))
    except CredentialUnavailable:
        raise _invalid() from None


def check(db, scope: Scope, endpoint: str, credential_id: int, version: int, *, shared=False) -> str:
    binding, _ = _read(db, scope, target(endpoint), credential_id, version, shared)
    return binding.fingerprint


class Session:
    def __init__(self, peer, recheck):
        self._peer = peer
        self._recheck = recheck
        self.subject = peer.subject
        self.protocol_version = peer.protocol_version
        self.endpoint_fingerprint = peer.endpoint_fingerprint

    async def list_tools(self) -> list[types.Tool]:
        self._recheck()
        return await self._peer.list_tools()

    async def call_tool(self, name: str, args: dict, *, authorize: Callable[[], None]) -> types.CallToolResult:
        if not self.subject:
            raise _invalid()
        self._recheck()
        if authorize() is not None:
            raise _invalid()
        return await self._peer.invoke(name, args)


@asynccontextmanager
async def session(db, scope: Scope, endpoint: str, credential_id: int, version: int, *,
                  shared=False, timeout=10):
    site = target(endpoint)
    with scoped(db, scope):
        binding, secret = _read(db, scope, site, credential_id, version, shared)

    def recheck():
        with scoped(db, scope):
            if check(db, scope, endpoint, credential_id, version, shared=shared) != binding.fingerprint:
                raise _invalid()

    async with network.connect(site, secret.get_secret_value(), timeout=timeout) as peer:
        yield Session(peer, recheck)


@dataclass(frozen=True)
class Verification:
    same_endpoint: bool
    same_subject: bool


async def verify(db, scope, endpoint, credential_id, version, *, fingerprint, subject, shared=False):
    with scoped(db, scope):
        if check(db, scope, endpoint, credential_id, version, shared=shared) != fingerprint:
            return Verification(False, False)
    async with session(db, scope, endpoint, credential_id, version, shared=shared) as peer:
        await peer.list_tools()
        return Verification(peer.endpoint_fingerprint == fingerprint, bool(subject and peer.subject == subject))


async def rotate(db, scope, endpoint, credential_id, version, token, *, subject, shared=False):
    site = target(endpoint)
    with scoped(db, scope):
        binding, old = _read(db, scope, site, credential_id, version, shared, manage=True)
    async with network.connect(site, old.get_secret_value(), timeout=10) as peer:
        if not subject or subject != peer.subject:
            raise _invalid()
    async with network.connect(site, _token(token), timeout=10) as peer:
        if not subject or subject != peer.subject:
            raise _invalid()
        await peer.list_tools()
    with scoped(db, scope):
        current, _ = _read(db, scope, target(endpoint), credential_id, version, shared, manage=True)
        if current != binding or not db.execute(
            """UPDATE mcp_credential SET revoked_at=clock_timestamp()
               WHERE (credential_id,version)=(%s,%s) AND revoked_at IS NULL RETURNING version""",
            (credential_id, version),
        ).fetchone():
            raise _invalid()
        Binding(binding.org, binding.workspace, binding.owner, credential_id, version + 1,
                endpoint, binding.fingerprint).insert(db, token)
    return version + 1

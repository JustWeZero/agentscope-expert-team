"""Deployment-only directory. Each mode gets a separate instance."""

import hmac
import json
import re
import ssl
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import UUID

from pydantic import SecretStr

from app.storage import Scope
from contracts.models import Blocked, Mode

ENDPOINT = "https://api.deepseek.com/chat/completions"


@dataclass(frozen=True)
class Connection:
    scope: Scope
    ref: UUID
    provider: str
    model: str
    mode: Mode
    endpoint: str = field(default="", repr=False)
    credential_version: UUID | None = None

    def __post_init__(self):
        if self.mode == "live":
            valid = self.endpoint == ENDPOINT and self.provider == "deepseek"
        elif self.mode == "controlled":
            valid = re.fullmatch(
                r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/chat/completions", self.endpoint
            )
        elif self.mode == "deterministic":
            valid = not self.endpoint and self.credential_version is None
        else:
            valid = False
        if (
            not valid
            or not self.model
            or not self.provider
            or (self.mode != "deterministic" and self.credential_version is None)
        ):
            raise ValueError("invalid route")

    def fingerprint(self):
        parts = [
            self.scope.scope_id,
            str(self.ref),
            self.mode,
            self.endpoint,
            self.provider,
            self.model,
            str(self.credential_version),
        ]
        return sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


class Broker:
    """Secrets never form part of the release, prompt or serializable response."""

    def __init__(self, mode: Mode, entries: list[tuple[Connection, SecretStr | None]]):
        self.mode = mode
        self.tls = ssl.create_default_context() if mode != "deterministic" else None
        self._routes = {}
        for route, secret in entries:
            if (
                route.mode != mode
                or route.ref in self._routes
                or (mode == "deterministic") != (secret is None)
            ):
                raise ValueError("inconsistent deployment")
            if secret is not None and not re.fullmatch(
                r"[!-~]{12,4096}", secret.get_secret_value()
            ):
                raise ValueError("invalid credential")
            self._routes[route.ref] = (route, secret)

    def signature(self, route: Connection) -> bytes:
        """Pin the credential material as well as the immutable version reference."""
        if route.mode == "deterministic":
            return route.fingerprint()
        key = self.authorize(route).get_secret_value().encode("ascii")
        return hmac.digest(key, route.fingerprint(), "sha256")

    def resolve(self, scope: Scope, ref: UUID, fingerprint: bytes):
        pair = self._routes.get(ref)
        if pair is None:
            raise Blocked("configuration_missing")
        route, _ = pair
        if route.scope != scope or not hmac.compare_digest(
            self.signature(route), fingerprint
        ):
            raise Blocked("configuration_changed")
        return route

    def authorize(self, route: Connection) -> SecretStr:
        pair = self._routes.get(route.ref)
        if not pair or pair[0] != route or pair[1] is None:
            raise Blocked("credential_unavailable")
        return pair[1]

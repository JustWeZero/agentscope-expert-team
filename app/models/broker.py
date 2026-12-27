"""Deployment-only directory. Each mode gets a separate instance."""

import hmac
import json
import re
import ssl
from dataclasses import dataclass, field
from hashlib import sha256
from typing import get_args
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr

from app.storage import Scope
from contracts.models import Blocked, Mode, ModelProtocol
from contracts.tasks import Effort

ENDPOINT = "https://api.deepseek.com/chat/completions"
CHAT = "/chat/completions"
PATHS = {"chat": CHAT, "responses": "/responses"}


def chat_endpoint(base: str) -> str:
    return model_endpoint(base, "chat")


def model_endpoint(base: str, protocol: ModelProtocol) -> str:
    """Normalize a deployment-approved HTTPS base, never a task-supplied URL."""
    base = base.removesuffix("/")
    if not re.fullmatch(
        r"https://(?:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
        r"|[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?)"
        r"(?::[1-9][0-9]{0,4})?(?:/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)*",
        base,
    ) or base.lower().endswith(("/responses", "/completions")):
        raise ValueError("invalid model base")
    if urlsplit(base).port == 0:
        raise ValueError("invalid model port")
    return base + PATHS[protocol]


@dataclass(frozen=True)
class Connection:
    scope: Scope
    ref: UUID
    provider: str
    model: str
    mode: Mode
    endpoint: str = field(default="", repr=False)
    credential_version: UUID | None = None
    stream: bool = True
    include_usage: bool = True
    protocol: ModelProtocol = "chat"
    temperature: float | None = None
    max_output_tokens: int | None = None
    effort: Effort = "default"
    supports_images: bool = False

    def __post_init__(self):
        if self.protocol not in PATHS or self.effort not in get_args(Effort):
            raise ValueError("invalid model options")
        suffix = PATHS[self.protocol]
        if self.mode == "live":
            if self.provider == "deepseek":
                valid = self.endpoint == ENDPOINT and self.protocol == "chat"
            elif self.provider == "local-vllm":
                valid = (
                    re.fullmatch(
                        r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/v1" + suffix,
                        self.endpoint,
                    )
                    and urlsplit(self.endpoint).port
                )
            else:
                valid = (
                    self.endpoint != ENDPOINT
                    and model_endpoint(self.endpoint.removesuffix(suffix), self.protocol)
                    == self.endpoint
                )
        elif self.mode == "controlled":
            valid = (
                re.fullmatch(
                    r"http://127\.0\.0\.1:[1-9][0-9]{0,4}(?:/v1)?" + suffix,
                    self.endpoint,
                )
                and urlsplit(self.endpoint).port
            )
        elif self.mode == "deterministic":
            valid = not self.endpoint and self.credential_version is None
        else:
            valid = False
        if (
            not valid
            or not self.model.strip()
            or not self.model.isprintable()
            or not self.provider.strip()
            or not self.provider.isprintable()
            or type(self.stream) is not bool
            or type(self.supports_images) is not bool
            or (self.supports_images and self.mode == "deterministic")
            or type(self.include_usage) is not bool
            or (self.include_usage and (not self.stream or self.protocol != "chat"))
            or (self.temperature is not None and (
                type(self.temperature) not in (int, float) or not 0 <= self.temperature <= 2
            ))
            or (self.max_output_tokens is not None and (
                type(self.max_output_tokens) is not int or not 1 <= self.max_output_tokens < 2**31
            ))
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
        if not (self.stream and self.include_usage):
            parts.extend([self.stream, self.include_usage])
        if (
            self.protocol != "chat" or self.temperature is not None
            or self.max_output_tokens is not None or self.effort != "default"
        ):
            temp = None if self.temperature is None else float(self.temperature)
            parts.extend([self.protocol, temp, self.max_output_tokens, self.effort])
        if self.supports_images:
            parts.append("image_input")
        return sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


class Broker:
    """Secrets never form part of the release, prompt or serializable response."""

    def __init__(
        self,
        mode: Mode,
        entries: list[tuple[Connection, SecretStr | None]],
        *,
        allowed_bases: set[str] | None = None,
        local_vllm_port: int | None = None,
    ):
        approved = {
            model_endpoint(base, protocol)
            for base in allowed_bases or ()
            for protocol in PATHS
        }
        if local_vllm_port is not None:
            if type(local_vllm_port) is not int or not 1024 <= local_vllm_port <= 65535:
                raise ValueError("invalid local vLLM port")
            approved.update(
                f"http://127.0.0.1:{local_vllm_port}/v1{suffix}"
                for suffix in PATHS.values()
            )
        self.mode = mode
        self.tls = ssl.create_default_context() if mode != "deterministic" else None
        self._routes = {}
        for route, secret in entries:
            if (
                route.mode != mode
                or (
                    mode == "live"
                    and route.endpoint != ENDPOINT
                    and route.endpoint not in approved
                )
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

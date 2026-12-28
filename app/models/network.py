"""Resolve deployment-approved model targets once per outbound request."""

import asyncio
import json
import os
import re
import socket
import ssl
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    model_validator,
)

from app.identity import Rejected
from app.models.broker import CHAT, ENDPOINT, PATHS, Broker, Connection, model_endpoint
from app.models.gateway import Gateway
from contracts.models import Blocked

PRIVATE = tuple(
    map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
)


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    label: str = Field(min_length=1, max_length=80)
    base: str
    networks: tuple[str, ...] = ()
    ca_file: str | None = None
    image_models: tuple[str, ...] = ()

    @model_validator(mode="after")
    def approved(self):
        if any(
            not 0 < len(name) <= 200 or name.strip() != name or not name.isprintable()
            for name in self.image_models
        ):
            raise ValueError("invalid image model")
        if self.id == "deepseek":
            if self.base != ENDPOINT.removesuffix(CHAT) or self.networks or self.ca_file is not None:
                raise ValueError("invalid DeepSeek endpoint")
        elif self.id == "local-vllm":
            if not re.fullmatch(
                r"http://127\.0\.0\.1:[1-9][0-9]{3,4}/v1", self.base
            ) or (urlsplit(self.base).port < 1024 or self.ca_file or self.networks):
                raise ValueError("invalid local deployment")
        else:
            if not self.networks or self.base.endswith("/"):
                raise ValueError("an internal provider needs explicit networks")
            model_endpoint(self.base, "chat")
            for value in self.networks:
                network = ip_network(value)
                if not any(
                    network.version == base.version and network.subnet_of(base)
                    for base in PRIVATE
                ):
                    raise ValueError("not a private deployment network")
        return self

    def tls(self):
        try:
            return ssl.create_default_context(cafile=self.ca_file)
        except (OSError, ValueError):
            raise Blocked("configuration_missing") from None

    async def resolve(self, endpoint: str, headers: dict):
        if endpoint not in {
            self.base + suffix for suffix in (*PATHS.values(), "/models")
        }:
            raise Blocked("configuration_changed")
        if self.id == "deepseek":
            if endpoint not in (ENDPOINT, self.base + "/models"):
                raise Blocked("configuration_changed")
            return endpoint, {}
        if self.id == "local-vllm":
            return endpoint, {}
        url = httpx.URL(endpoint)
        records = await asyncio.get_running_loop().getaddrinfo(
            url.host, url.port or 443, type=socket.SOCK_STREAM
        )
        addresses = [ip_address(record[4][0]) for record in records]
        permitted = tuple(map(ip_network, self.networks))
        if not addresses or not all(
            any(ip in net for net in permitted) for ip in addresses
        ):
            raise Blocked("forbidden")
        headers["Host"] = url.netloc.decode("ascii")
        return url.copy_with(host=str(addresses[0])), {"sni_hostname": url.host}

    async def destination(self, route: Connection, headers: dict):
        if route.provider != self.id:
            raise Blocked("configuration_changed")
        return await self.resolve(route.endpoint, headers)

    def gateway(self, route: Connection, secret: SecretStr) -> Gateway:
        local = self.id == "local-vllm"
        broker = Broker(
            "live",
            [(route, secret)],
            allowed_bases=set() if local else {self.base},
            local_vllm_port=urlsplit(self.base).port if local else None,
        )
        broker.tls = self.tls()
        return Gateway(broker, timeout=75, resolver=self.destination)

    async def discover(self, credential: SecretStr, recheck) -> list[str]:
        key = credential.get_secret_value()
        headers = {"Authorization": "Bearer " + key, "Accept-Encoding": "identity"}
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(
                verify=self.tls(), timeout=10, follow_redirects=False, trust_env=False
            ) as client,
        ):
            url, extensions = await self.resolve(self.base + "/models", headers)
            recheck()
            async with client.stream(
                "GET", url, headers=headers, extensions=extensions
            ) as response:
                if response.status_code != 200:
                    raise Blocked("upstream_rejected")
                raw = bytearray()
                async for part in response.aiter_raw():
                    if len(raw) + len(part) > 1024 * 1024:
                        raise Blocked("response_too_large")
                    raw.extend(part)
        try:
            rows = json.loads(raw)["data"]
            if not isinstance(rows, list):
                raise ValueError
            names = []
            for row in rows:
                name = row["id"]
                if (
                    not isinstance(name, str)
                    or not 0 < len(name) <= 200
                    or name.strip() != name
                    or not name.isprintable()
                    or key in name
                ):
                    raise ValueError
                names.append(name)
            return sorted(set(names))
        except (ValueError, TypeError, KeyError, RecursionError):
            raise Blocked("invalid_identifier") from None


def targets() -> dict[str, Target]:
    try:
        items = TypeAdapter(list[Target]).validate_json(
            os.getenv("AET_MODEL_TARGETS", "[]")
        )
        result = {item.id: item for item in items}
        if len(result) != len(items):
            raise ValueError
        return result
    except ValueError:
        raise Rejected(
            503, "model_configuration", "请部署方检查模型接入目标配置。"
        ) from None

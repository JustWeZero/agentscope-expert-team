"""Validate package manifests without running package content."""

from hashlib import sha256
from typing import Literal

from pydantic import Field, model_validator

from contracts.tasks import Wire
from contracts.tools import Key
from contracts.tools.mcp import Fingerprint, ToolSpec, payload

PACK_BYTES = 256 * 1024
Load = Literal["preload", "lazy"]


class Tool(Wire, frozen=True):
    spec: ToolSpec
    load: Load = "lazy"
    fields: tuple[Key, ...] = Field(default=(), strict=False, max_length=16)


class ArchiveInfo(Wire, frozen=True):
    digest: Fingerprint
    files: int
    size: int


class Skill(Wire, frozen=True):
    name: Key
    description: str = Field(max_length=512)
    load: Load = "lazy"
    archive: ArchiveInfo | None = Field(default=None, exclude_if=lambda v: v is None)
    text: str = Field(min_length=1, max_length=32768)

    def fingerprint(self) -> str:
        return sha256(payload(self.model_dump(), 128 * 1024)).hexdigest()


class PackageHeader(Wire, frozen=True):
    name: str = Field(min_length=1, max_length=60, pattern=r"^\S(?:.*\S)?$")
    endpoint: str | None = Field(default=None, max_length=1024)
    credential_variable: str | None = Field(default=None, pattern=r"^[A-Z_][A-Z0-9_]{0,63}$")
    tools: tuple[Tool, ...] = Field(default=(), strict=False, max_length=32)

    @model_validator(mode="after")
    def endpoint_matches_tools(self):
        if self.endpoint:
            from app.gateway.mcp.transport import endpoint_url

            endpoint_url(self.endpoint)
        if (self.tools or self.credential_variable) and not self.endpoint:
            raise ValueError("tool packages require an MCP endpoint")
        names = {tool.spec.name for tool in self.tools}
        if len(names) != len(self.tools):
            raise ValueError("duplicate package tool")
        if any(len(set(tool.fields)) != len(tool.fields) for tool in self.tools):
            raise ValueError("duplicate result field")
        return self


class RepositorySource(Wire, frozen=True):
    repository: str
    commit: str
    path: str


class Manifest(PackageHeader):
    skills: tuple[Skill, ...] = Field(default=(), strict=False, max_length=32)
    skill_source: Literal["zip"] | RepositorySource | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def usable(self):
        names = {skill.name for skill in self.skills}
        if len(names) != len(self.skills) or not (self.skills or self.tools):
            raise ValueError("empty package or duplicate skill")
        payload(self.model_dump(), PACK_BYTES)
        return self

    def metadata(self) -> dict:
        return {
            **self.model_dump(include={"skill_source"}),
            "name": self.name,
            "endpoint": self.endpoint,
            "credential_variable": self.credential_variable,
            "tools": [{
                "name": item.spec.name, "description": item.spec.description,
                "load": item.load, "fields": item.fields, "fingerprint": item.spec.fingerprint(),
            } for item in self.tools],
            "skills": [{
                "name": item.name, "description": item.description,
                "load": item.load, "fingerprint": item.fingerprint(),
                **item.model_dump(include={"archive"}),
            } for item in self.skills],
        }

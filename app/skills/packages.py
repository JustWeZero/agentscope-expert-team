"""Validate package manifests without running package content."""

import base64
import binascii
import json
from hashlib import sha256
from io import BytesIO
from typing import Literal
from zipfile import BadZipFile, ZipFile

from pydantic import Field, model_validator

from contracts.tasks import Wire
from contracts.tools import Key
from contracts.tools.mcp import ToolSpec, payload

PACK_BYTES = 256 * 1024
Load = Literal["preload", "lazy"]


class Tool(Wire, frozen=True):
    spec: ToolSpec
    load: Load = "lazy"
    fields: tuple[Key, ...] = Field(default=(), strict=False, max_length=16)


class SkillHeader(Wire, frozen=True):
    name: Key
    description: str = Field(max_length=512)
    load: Load = "lazy"


class Skill(SkillHeader):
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
            } for item in self.skills],
        }


class _ManifestIndex(PackageHeader):
    skills: tuple[SkillHeader, ...] = Field(default=(), strict=False, max_length=32)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manifest field")
        result[key] = value
    return result


def load_package(encoded: str) -> tuple[Manifest, str]:
    if len(encoded) > (PACK_BYTES + 2) // 3 * 4:
        raise ValueError("package too large")
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > PACK_BYTES:
            raise ValueError("package too large")
        with ZipFile(BytesIO(raw)) as archive:
            files = archive.infolist()
            if (
                len(files) > 33 or len({entry.filename for entry in files}) != len(files)
                or sum(entry.file_size for entry in files) > PACK_BYTES
            ):
                raise ValueError("invalid package entries")
            data = json.loads(archive.read("manifest.json"), object_pairs_hook=_unique)
            index = _ManifestIndex.model_validate(data)
            expected = {"manifest.json", *(f"skills/{skill.name}.md" for skill in index.skills)}
            if set(archive.namelist()) != expected:
                raise ValueError("package contains undeclared entries")
            skills = [
                dict(skill.model_dump(), text=archive.read(f"skills/{skill.name}.md").decode())
                for skill in index.skills
            ]
            manifest = Manifest.model_validate(dict(index.model_dump(), skills=skills))
    except (BadZipFile, KeyError, UnicodeError, RuntimeError, binascii.Error):
        raise ValueError("invalid package") from None
    return manifest, sha256(raw).hexdigest()

"""Immutable references and bounded read-only MCP tool definitions."""

import json
from hashlib import sha256
from typing import Annotated

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import Field, field_validator

from contracts.tasks import Id, Version, Wire
from contracts.tools import Key

Fingerprint = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_SCHEMA_KEYS = {
    "type", "title", "description", "properties", "required", "additionalProperties",
    "items", "enum", "default", "minLength", "maxLength", "minimum", "maximum",
    "minItems", "maxItems", "anyOf", "const",
}


def payload(value: object, limit: int = 16384) -> bytes:
    try:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid JSON value") from None
    if len(raw) > limit:
        raise ValueError("JSON value too large")
    return raw


def _schema(value: dict, depth: int = 0) -> None:
    if not isinstance(value, dict) or value.keys() - _SCHEMA_KEYS or depth > 8:
        raise ValueError("unsupported JSON schema")
    for item in value.get("properties", {}).values():
        _schema(item, depth + 1)
    if "items" in value:
        _schema(value["items"], depth + 1)
    for item in value.get("anyOf", ()):
        _schema(item, depth + 1)
    extra = value.get("additionalProperties", False)
    if not isinstance(extra, bool):
        _schema(extra, depth + 1)


class ToolSpec(Wire, frozen=True):
    name: Key
    description: str = Field(max_length=512)
    parameters: dict

    @field_validator("parameters")
    @classmethod
    def input_schema(cls, value: dict) -> dict:
        value = {"additionalProperties": False, **value}
        payload(value)
        try:
            Draft202012Validator.check_schema(value)
            _schema(value)
        except (SchemaError, ValueError, AttributeError, TypeError) as exc:
            raise ValueError("unsupported tool input schema") from exc
        if value.get("type") != "object" or value.get("additionalProperties") is not False:
            raise ValueError("tool inputs must declare their allowed fields")
        return value

    def fingerprint(self) -> str:
        return sha256(payload(self.model_dump())).hexdigest()

    def declaration(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name, "description": self.description, "parameters": self.parameters,
            },
        }

    def accepts(self, arguments: dict) -> bool:
        try:
            payload(arguments)
        except ValueError:
            return False
        return Draft202012Validator(self.parameters).is_valid(arguments)


class ToolRef(Wire, frozen=True):
    package_id: Id
    version: Version
    name: Key
    fingerprint: Fingerprint


class SkillRef(Wire, frozen=True):
    package_id: Id
    version: Version
    name: Key
    fingerprint: Fingerprint

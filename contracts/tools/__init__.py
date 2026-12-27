"""Deployment contract for a scoped, synchronous read-only record source."""

import json
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, model_validator

from contracts.tasks import Message, Wire

Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class ReadTool(Wire, frozen=True):
    name: Key
    description: Annotated[Message, Field(max_length=512)]
    object_id: Key
    fields: tuple[Key, ...] = Field(min_length=1, max_length=32)
    capability: Literal["read"] = "read"
    adapter: Literal["record.v1"] = "record.v1"

    display_fields: tuple[Key, ...] = ()

    @model_validator(mode="after")
    def displayable(self):
        if not set(self.display_fields) <= set(self.fields):
            raise ValueError("cannot display an undeclared field")
        return self

    def fingerprint(self):
        # Keep the exact signature of pre-display releases.
        data = self.model_dump(
            exclude=set() if self.display_fields else {"display_fields"}
        )
        return sha256(json.dumps(data, sort_keys=True).encode()).digest()

    def declaration(self):
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "object_id": {"type": "string", "enum": [self.object_id]},
                        "field": {"type": "string", "enum": list(self.fields)},
                    },
                    "required": ["object_id", "field"],
                    "additionalProperties": False,
                },
            },
        }


class ReadInput(Wire):
    object_id: Key
    field: Key

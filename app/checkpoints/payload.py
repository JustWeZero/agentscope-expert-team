"""Canonical checkpoint payload. Never serialize endpoint configuration or credentials."""

import json
import re
from dataclasses import dataclass
from typing import Self
from uuid import UUID

from pydantic import ConfigDict, Field, JsonValue, model_validator

from app.sandbox import FileVersion, Owner
from contracts.tasks import Wire

FORMAT = 1
FRAMEWORK = "2.0.13"


class Blocked(RuntimeError):
    """A caller must stop progression. No fallback to an older checkpoint."""


class Pending(Wire):
    model_config = ConfigDict(hide_input_in_errors=True)
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    input: str
    source: str = Field(min_length=1)


class State(Wire):
    model_config = ConfigDict(hide_input_in_errors=True)
    context: dict[str, JsonValue]
    results: dict[str, JsonValue]
    pending: list[Pending]
    watermark: int = Field(ge=0)
    wait_version: int = Field(ge=0, default=0)
    remaining_ms: int | None = Field(ge=0, default=None)
    receipts: dict[str, str] = Field(default_factory=dict)
    remaining: int | None = Field(ge=0, default=None)
    credential_refs: list[UUID] = Field(default_factory=list)
    agent_state: dict[str, JsonValue] | None = None
    agent_name: str = Field(default="expert", min_length=1)
    reply_id: str | None = None

    @model_validator(mode="after")
    def validate_calls(self) -> Self:
        calls = {c.id: (c.name, c.input) for c in self.pending}
        if len(calls) != len(self.pending) or calls.keys() & self.results.keys():
            raise ValueError("ambiguous pending calls")
        if not self.receipts.keys() <= calls.keys():
            raise ValueError("receipt without pending call")
        if self.agent_state is not None:
            from agentscope import __version__
            from agentscope.state import AgentState

            state = AgentState.model_validate_json(encode(self.agent_state))
            if __version__ != FRAMEWORK or state.reply_id != self.reply_id:
                raise ValueError("incompatible AgentState or reply")
            message = state.get_reply_message()
            if message is not None:
                if (
                    message.name != self.agent_name
                    or sum(m.id == self.reply_id for m in state.context) != 1
                ):
                    raise ValueError("wrong or ambiguous reply author")
                for kind in ("tool_call", "tool_result"):
                    ids = [b.id for b in message.get_content_blocks(kind)]
                    if len(ids) != len(set(ids)):
                        raise ValueError("duplicate call or result")
            elif self.reply_id:
                raise ValueError("missing reply")
            unfinished = state.get_unfinished_tool_calls(self.agent_name)
            if calls != {c.id: (c.name, c.input) for c in unfinished}:
                raise ValueError("incomplete or conflicting pending ledger")
        return self


def encode(data) -> bytes:
    return json.dumps(
        data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()


def check_fields(data):
    if isinstance(data, dict):
        for k, v in data.items():
            if re.sub("[^a-z]", "", k.lower()) in {
                "apikey",
                "xapikey",
                "bearertoken",
                "password",
                "secret",
                "secretkey",
                "authorization",
                "accesstoken",
                "refreshtoken",
                "privatekey",
                "clientsecret",
                "secretaccesskey",
            }:
                raise ValueError("credential field in checkpoint")
            check_fields(v)
    elif isinstance(data, str) and data.lstrip().startswith(("{", "[")):
        try:
            nested = json.loads(data)
        except ValueError:
            return
        check_fields(nested)
    elif isinstance(data, list):
        for v in data:
            check_fields(v)


def validate_path(name):
    parts = name.split("/")
    if (
        not name.isprintable()
        or len(name.encode()) > 256
        or ":" in name
        or "\\" in name
        or len(parts) > 16
        or {"", ".", ".."} & set(parts)
        or any(len(p.encode()) > 255 for p in parts)
    ):
        raise ValueError("unsafe work file")


def _tree(files):
    for name in files:
        parts = name.split("/")
        if any("/".join(parts[:i]) in files for i in range(1, len(parts))):
            raise ValueError("file shadows a directory")


def payload(files: dict[str, bytes], state: State) -> dict[str, bytes]:
    encoded = state.model_dump(mode="json")
    check_fields(encoded)
    data = encode(encoded)
    # Revalidate nested mutables and the serialized representation.
    State.model_validate_json(data)
    parts = {"state": data}
    for name, content in files.items():
        validate_path(name)
        if not isinstance(content, bytes):
            raise TypeError("expected file bytes")
        parts["work/" + name] = content
    _tree(files)
    return parts


@dataclass(frozen=True)
class Snapshot:
    owner: Owner
    step: int
    files: dict[str, bytes]
    state: State
    _pins: dict[str, tuple[int, str]]

    def file_version(self, path: str) -> FileVersion:
        size, digest = self._pins[path]
        return FileVersion(
            owner=self.owner, path=path, step=self.step, size=size, sha256=digest
        )


def snapshot(owner, step, objects, entries):
    raw = objects.pop("state")
    state = State.model_validate_json(raw)
    files = {}
    pins = {}
    for name, data in objects.items():
        if not name.startswith("work/"):
            raise Blocked("invalid logical name")
        path = name[5:]
        validate_path(path)
        files[path] = data
        pins[path] = (len(data), entries[name][1])
    _tree(files)
    return Snapshot(owner, step, files, state, pins)

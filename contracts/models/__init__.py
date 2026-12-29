"""Platform-facing turn input. No runtime model, URL, key or mode."""

import base64
import json
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from contracts.tasks import Effort, Id, Message, Version, Wire

from .chat import Exchange, Tool, check_pairs

Mode = Literal["live", "controlled", "deterministic"]
ModelProtocol = Literal["chat", "responses"]


class Prompt(Wire, frozen=True, revalidate_instances="always"):
    step_no: Version
    request_no: Version
    purpose: Literal["initial", "summary", "continuation"]
    message: Message
    call_path: str = Field(default="root", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    retry_of: UUID | None = None
    history: tuple[tuple[Message, Message], ...] = Field(default=(), repr=False)
    effort: Effort = "default"
    summary: Message | None = Field(default=None, repr=False)
    tools: tuple[Tool, ...] = Field(default=(), repr=False)
    exchanges: tuple[Exchange, ...] = Field(default=(), repr=False)
    # Current-turn inputs stay out of logs, snapshots and any worker serialization.
    images: tuple[str, ...] = Field(default=(), repr=False, exclude=True)
    documents: tuple[tuple[str, str], ...] = Field(default=(), repr=False, exclude=True)
    guides: tuple[tuple[Id, Message], ...] = Field(default=(), max_length=8, repr=False)
    final_draft: Message | None = Field(default=None, repr=False)
    job_evidence: Message | None = Field(default=None, repr=False)
    job_answers: tuple[tuple[Message, Message], ...] = Field(default=(), repr=False)

    @field_validator("images")
    @classmethod
    def embedded_only(cls, values):
        for value in values:
            kind, _, encoded = value.partition(",")
            if (
                kind
                not in {
                    "data:image/png;base64",
                    "data:image/jpeg;base64",
                    "data:image/webp;base64",
                }
                or not encoded
            ):
                raise ValueError("expected an embedded raster image")
            if (
                base64.b64encode(base64.b64decode(encoded, validate=True)).decode()
                != encoded
            ):
                raise ValueError("expected canonical base64")
        return values

    @field_validator("tools", "exchanges", mode="before")
    @classmethod
    def freeze_items(cls, value):
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def check_tools(self):
        if self.job_answers and not self.job_evidence:
            raise ValueError("job answers require a result continuation")
        if self.job_evidence and (
            self.purpose != "continuation" or self.tools or self.exchanges
        ):
            raise ValueError("job evidence requires a text-only continuation")
        if self.final_draft is not None and (
            self.purpose != "continuation"
            or not self.guides
            or self.tools
            or self.exchanges
        ):
            raise ValueError("final guidance requires a text-only continuation")
        if self.guides and (
            self.compact or len({key for key, _ in self.guides}) != len(self.guides)
        ):
            raise ValueError("invalid guidance sequence")
        if self.compact and (self.images or self.documents):
            raise ValueError("summary cannot include attachments")
        if not self.tools and not self.exchanges:
            return self
        if self.compact:
            raise ValueError("summary cannot include tools")
        names = set()
        for tool in self.tools:
            fn = tool["function"]
            if fn["name"] in names or fn["parameters"].get("type") != "object":
                raise ValueError("invalid tool declaration")
            names.add(fn["name"])
        if self.exchanges:
            if self.purpose != "continuation":
                raise ValueError("tool transcript requires continuation")
            check_pairs(self.exchanges, names)
        return self

    @field_validator("history", mode="before")
    @classmethod
    def freeze_history(cls, value):
        if isinstance(value, list):
            return tuple(
                tuple(pair) if isinstance(pair, list) else pair for pair in value
            )
        return value

    @property
    def compact(self) -> bool:
        return self.purpose == "summary"

    def input_hash(self) -> bytes:
        # Preserve the 0013 digest for all existing no-tool requests.
        exclude = {"step_no", "request_no", "call_path", "retry_of"}
        if self.job_evidence is None:
            exclude.add("job_evidence")
        if not self.job_answers:
            exclude.add("job_answers")
        if not self.guides:
            exclude.add("guides")
        if self.final_draft is None:
            exclude.add("final_draft")
        if not self.tools and not self.exchanges:
            exclude.update(("tools", "exchanges"))
        body = self.model_dump(mode="json", exclude=exclude)
        if self.images or self.documents:
            body.update(images=self.images, documents=self.documents)
        return sha256(
            json.dumps(
                body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).digest()


REASONS = frozenset(
    [
        "callback_failed",
        "already_registered",
        "authentication",
        "binding_invalid",
        "binding_revoked",
        "configuration_changed",
        "configuration_missing",
        "context_full",
        "summary_failed",
        "credential_unavailable",
        "definition_changed",
        "filtered",
        "forbidden",
        "incomplete",
        "invalid_identifier",
        "invalid_stream",
        "invalid_tool",
        "invalid_usage",
        "ledger_conflict",
        "length",
        "missing_finish",
        "missing_terminal",
        "mixed_generation",
        "mode_mismatch",
        "model_disabled",
        "rate_limited",
        "refused",
        "response_too_large",
        "sensitive_response",
        "timeout",
        "transport_unknown",
        "unexpected_source",
        "unsupported_finish",
        "unsupported_image",
        "upstream_rejected",
        "upstream_unknown",
    ]
)


class Blocked(Exception):
    """Safe, bounded reason. No untrusted exception or HTTP content."""

    def __init__(self, code: str):
        code = code if code in REASONS else "interrupted"
        super().__init__(code)
        self.code = code

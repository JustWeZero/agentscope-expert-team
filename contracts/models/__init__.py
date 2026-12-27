"""Platform-facing turn input. No runtime model, URL, key or mode."""

from typing import Literal

from pydantic import Field

from contracts.tasks import Effort, Message, Version, Wire

Mode = Literal["live", "controlled", "deterministic"]


class Prompt(Wire, frozen=True):
    step_no: Version
    message: Message
    history: list[tuple[Message, Message]] = Field(default_factory=list, repr=False)
    effort: Effort = "default"
    summary: Message | None = Field(default=None, repr=False)
    compact: bool = False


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
        "unexpected_source",
        "unsupported_finish",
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

"""Task v1 wire types."""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


def bigint(value: str) -> str:
    if int(value) > 2**63 - 1:
        raise ValueError("out of range")
    return value


def nonblank(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("invalid message")
    return value


Id = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(bigint)]
Counter = Annotated[
    str, Field(pattern=r"^(0|[1-9][0-9]{0,18})$"), AfterValidator(bigint)
]
Version = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
Message = Annotated[str, Field(max_length=32000), AfterValidator(nonblank)]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]
Operation = Literal[
    "submit", "cancel", "reply", "retry", "revise", "guide", "follow_up", "reopen"
]
Effort = Literal["default", "off", "low", "medium", "high"]
ProtocolV1 = Annotated[int, Field(strict=True, ge=1, le=1)]


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Rename(Wire):
    title: Annotated[str, Field(max_length=80), AfterValidator(nonblank)]


EntryMode = Literal["chat", "supervisor", "mention", "once"]


class FileRef(Wire):
    file_id: Id
    version: Version


class InstanceSelection(Wire):
    mode: Literal["auto", "new", "reuse"]
    id: Id | None = None

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if (self.id is not None) != (self.mode == "reuse"):
            raise ValueError("explicit instance required for reuse")
        return self


class Selection(Wire):
    conversation_id: Id | None = None
    read_only: bool = False
    resource_id: Id
    version: Version
    mode: EntryMode | None = None
    draft_id: Id | None = None
    attachments: list[FileRef] = Field(default_factory=list, max_length=8)
    instance: InstanceSelection | None = None

    @model_validator(mode="after")
    def validate_input(self):
        if bool(self.attachments) != bool(self.draft_id):
            raise ValueError("incomplete draft")
        if len({a.file_id for a in self.attachments}) != len(self.attachments):
            raise ValueError("duplicate attachment")
        return self


class Submit(Selection):
    command: Literal["submit"]
    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    message: Message
    effort: Effort = "default"


class Attempt(Wire):
    task_id: Id
    attempt_no: Version


class TaskAction(Attempt):
    revision_no: Version
    stop_epoch: Counter


class Cancel(TaskAction):
    command: Literal["cancel"]


class Retry(TaskAction):
    command: Literal["retry"]


class Revise(TaskAction):
    command: Literal["revise"]


class Guide(TaskAction):
    command: Literal["guide"]


class FollowUp(TaskAction):
    command: Literal["follow_up"]


class GuideInput(Guide):
    message: Message


class FollowUpInput(FollowUp):
    message: Message


class ReviseInput(Revise):
    message: Message


class InputReceipt(Wire):
    id: Id
    root_id: Id
    kind: Literal["guide", "follow_up"]
    message: Message
    state: Literal["queued", "applied", "discarded"]
    child_root_id: Id | None = None


class AttemptState(Attempt):
    revision_no: Version
    state: Literal["ready", "running", "waiting", "done", "failed", "cancelled"]


class Receipt(Wire):
    command: Operation
    receipt_id: UUID
    conversation_id: Id
    root_id: Id


class QuestionKey(Attempt):
    root_id: Id
    revision_no: Version
    question_id: Id
    wait_version: Version


class QuestionGuideInput(GuideInput, QuestionKey):
    """Queue guidance without closing the addressed question."""


class Question(QuestionKey):
    recipient_id: Id
    expert: str | None = Field(default=None, exclude_if=lambda value: value is None)
    text: Message


class InboxQuestion(Question):
    conversation_id: Id


class Inbox(Wire):
    questions: list[InboxQuestion]


class Reply(QuestionKey):
    command: Literal["reply"]
    answer: Message


class Source(Attempt):
    artifact_id: Id
    version: Version
    files: list[FileRef] = Field(default_factory=list, max_length=8)


class GoalSource(Wire):
    source_root_id: Id
    source_revision_no: Version
    sources: list[Source] = Field(max_length=8)

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        files = [(f.file_id, f.version) for s in self.sources for f in s.files]
        if len(files) > 8 or len(files) != len(set(files)):
            raise ValueError("duplicate or excessive file input")
        if len(self.sources) != len({s.artifact_id for s in self.sources}):
            raise ValueError("duplicate artifact")
        return self


class Preview(Selection):
    source: GoalSource | None = None


class Reopen(GoalSource):
    command: Literal["reopen"]
    conversation_id: Id
    resource_id: Id
    version: Version
    message: Message
    draft_id: Id | None = None
    attachments: list[FileRef] = Field(default_factory=list, max_length=8)
    fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    effort: Effort = "default"
    read_only: bool = False

    @model_validator(mode="after")
    def unique_inputs(self) -> Self:
        if bool(self.attachments) != bool(self.draft_id) or len(
            self.attachments
        ) != len({a.file_id for a in self.attachments}):
            raise ValueError("invalid attachment draft")
        return self


class Blocked(Wire):
    code: str
    reason: str
    responsible: str
    next_step: str


class Verification(Wire):
    root_id: Id
    operation_id: Id
    observation: Literal[
        "prepared",
        "sending",
        "accepted",
        "unknown",
        "succeeded",
        "failed",
        "remote_cancelled",
    ]
    tracking: Literal["active", "stopped"]
    queryable: bool
    query_ref: str | None
    channel: Literal["original", "none"]
    notice: str
    marked_at: datetime | None
    observed_at: datetime | None
    responsible: str
    next_step: str


class Binding(Wire):
    resource_id: Id
    version: Version
    binding_ref: UUID


class Task(Attempt, Binding):
    state: Literal["ready", "running", "waiting", "done", "failed", "cancelled"]


class TurnStats(Wire):
    elapsed_ms: int
    input_tokens: int | None
    output_tokens: int | None


class ResultRef(Wire):
    root_id: Id
    task_id: Id
    attempt_no: Version
    revision_no: Version
    ref: str
    version: Version


class Segment(Wire):
    text: str
    offset: int
    total: int
    has_more: bool
    version: Version


class ToolDetail(Wire):
    name: Key
    field: Key | None = None
    value: str | None = Field(default=None, max_length=32000, repr=False)
    error: (
        Literal["not_found", "invalid_arguments", "tool_error", "unavailable", "denied"]
        | None
    ) = None
    elapsed_ms: int | None = Field(default=None, ge=0)
    status: Literal["ok", "error"] | None = None
    detail: str | None = None
    structured: dict | None = None
    result_ref: ResultRef | None = None
    truncated: bool = False


class Trace(Wire):
    call_path: str | None = None
    call_ref: str | None = None
    ordinal: int | None = Field(default=None, ge=0)
    call_no: Version | None = None
    wait_version: Version | None = None


class Activity(Trace, Attempt):
    """Ordered public progress. Call IDs are local aliases."""

    event_id: Id
    kind: Literal[
        "step.completed",
        "expert.intermediate",
        "tool.started",
        "tool.delta",
        "tool.finished",
        "question.waiting",
        "question.resumed",
    ]
    step_no: Version | None = None
    purpose: Literal["initial", "continuation", "summary"] | None = None
    tool: ToolDetail | None = None
    delta: str | None = None


class Requirement(Wire):
    key: str
    reason: str
    next_step: str


class DeliveredFile(Wire):
    file_id: Id
    version: Version
    name: str


class DeliveryRef(ResultRef):
    key: str
    files: list[DeliveredFile] = Field(default_factory=list)


class HistoryTurn(Wire):
    attachments: list[DeliveredFile] = Field(default_factory=list)
    failed: bool = False
    partial: bool = False
    unmet_requirements: list[Requirement] = Field(default_factory=list)
    sources: list[DeliveryRef] = Field(default_factory=list)
    final_result_ref: DeliveryRef | None = None
    activity: list[Activity] = Field(default_factory=list)
    root_id: Id
    state: Literal["active", "waiting", "done", "partial", "failed", "cancelled"]
    message: Message | None
    answer: str | None = None
    reasoning: str | None = Field(default=None, repr=False)
    effort: Effort = "default"
    stats: TurnStats | None = None
    instance_id: Id | None = None
    revision_no: Version | None = None
    attempts: list[AttemptState] = Field(default_factory=list)
    inputs: list[InputReceipt] = Field(default_factory=list)


class ContextUsage(Wire):
    limit: int | None
    used: int | None
    cumulative: int | None
    partial: bool
    compressions: int
    compressing: bool


class StopBudget(Wire):
    step_no: Version
    remaining_steps: int = Field(ge=0)
    remaining_ms: int = Field(ge=0)


class TeamClock(Wire):
    queue_ms: int = Field(ge=0)
    active_ms: int = Field(ge=0)
    user_ms: int = Field(ge=0)
    external_ms: int = Field(ge=0)


class AttemptClock(TeamClock):
    task_id: Id
    attempt_no: Version
    retries_remaining: int = Field(ge=0, le=3)


class TeamBudgetStop(Wire):
    task_id: Id
    attempt_no: Version
    reason: Literal["queue", "attempt_active", "goal_active"]
    step_no: Version | None
    stopped_at: datetime


class TeamBudgetState(Wire):
    limits: dict[str, int]
    elapsed: TeamClock
    attempts: list[AttemptClock]
    stops: list[TeamBudgetStop]


class Snapshot(HistoryTurn):
    turn_number: int = Field(default=1, ge=1)
    later_turns: int = Field(default=0, ge=0)
    mode: EntryMode = "chat"
    context: ContextUsage | None = None
    conversation_id: Id
    revision_no: Version
    stop_epoch: Counter
    history: list[HistoryTurn] = Field(default_factory=list)
    progress: str | None = None
    budget: StopBudget | None = None
    team_budget: TeamBudgetState | None = None
    cursor: Counter
    task: Task
    blocked: Blocked | None
    allowed_actions: list[Cancel | Retry | Revise | Guide | FollowUp]
    verification: list[Verification]
    questions: list[Question]
    retry_remaining: int = Field(default=0, ge=0, le=3)


class Conversation(Snapshot):
    pending_count: int
    verification_ids: list[str]
    pending_operations: list[Verification]
    deletion_notice: str


class Event(Trace, Attempt):
    event_id: Id
    kind: str
    occurred_at: datetime
    delta: str | None = None
    step_no: Version | None = None
    purpose: Literal["initial", "continuation", "summary"] | None = None
    tool: ToolDetail | None = None


class EventPage(Wire):
    root_id: Id
    events: list[Event]
    cursor: Counter
    watermark: Counter
    has_more: bool


class ConversationEvent(Event):
    root_id: Id


class ConversationPage(Wire):
    conversation_id: Id
    events: list[ConversationEvent]
    cursor: Counter
    watermark: Counter
    has_more: bool


class StreamEvent(ConversationEvent):
    v: ProtocolV1
    previous: Counter


class StreamReset(Wire):
    v: ProtocolV1
    code: Literal["cursor_invalid", "access_lost"]


class ExecutionMessage(Attempt, Binding):
    v: ProtocolV1
    scope_id: Id
    root_id: Id
    revision_no: Version
    stop_epoch: Counter
    event_id: Id
    action: Literal["dispatch", "cancel"]
    action_version: str

    @model_validator(mode="after")
    def check_action_version(self) -> Self:
        if self.action_version != f"v1:{self.revision_no}:{self.stop_epoch}":
            raise ValueError("incompatible action version")
        return self

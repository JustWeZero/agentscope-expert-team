"""Catalog definitions and exact dependency references shared by drafts and releases."""

from graphlib import TopologicalSorter
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, field_validator, model_validator

from contracts.tasks import Id, Version, Wire
from contracts.tools import Key
from contracts.tools.mcp import Fingerprint, SkillRef, ToolRef
from contracts.tools.native import SPECS

Origin = Literal["personal", "shared", "preset"]
AgentKind = Literal["supervisor", "native", "external"]


def strip_name(value):
    return value.strip() if isinstance(value, str) else value


Name = Annotated[str, BeforeValidator(strip_name), Field(min_length=1, max_length=80)]


class ResourceRef(Wire, frozen=True):
    origin: Origin
    id: Id
    version: Version | None

    @model_validator(mode="after")
    def draft_is_personal(self) -> Self:
        if self.version is None and self.origin != "personal":
            raise ValueError("a draft reference must be personal")
        return self


class ConnectionRef(ResourceRef):
    origin: Literal["personal", "shared", "package"]
    version: Version
    tool: Key
    fingerprint: Fingerprint


class NativeRef(Wire, frozen=True):
    name: str

    @field_validator("name")
    @classmethod
    def supported(cls, name: str) -> str:
        if name not in SPECS:
            raise ValueError("unknown platform tool")
        return name


class Limits(Wire):
    max_output_tokens: Annotated[int, Field(ge=1, le=1_000_000)] | None = None

    @model_validator(mode="before")
    @classmethod
    def read_legacy_timeout(cls, value):
        if isinstance(value, dict) and "timeout_seconds" in value:
            return {k: v for k, v in value.items() if k != "timeout_seconds"}
        return value


class TeamBudget(Wire):
    parallel: Literal[4] = 4
    depth: Literal[1] = 1
    per_expert: int = Field(default=8, ge=1, le=1000)
    retries: int = Field(default=3, ge=0, le=3)
    queue_seconds: int = Field(default=900, ge=1, le=86400)

    @model_validator(mode="before")
    @classmethod
    def fixed_policy(cls, value):
        # Published definitions and existing drafts can predate the fixed policy.
        if isinstance(value, dict):
            value = dict(value, parallel=4, depth=1)
            value.pop("attempt_seconds", None)
            value.pop("active_seconds", None)
        return value


FieldNames = Annotated[list[Name], Field(max_length=32)]


class RequiredFile(Wire):
    name: Name
    must_contain: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=16
    )


class TeamStep(Wire):
    key: Name
    candidate: ResourceRef
    required: bool = True
    depends_on: FieldNames = Field(default_factory=list)
    read_only: bool = False
    allowed_tools: FieldNames | None = None
    input_fields: FieldNames = Field(default_factory=list)
    output_fields: FieldNames = Field(default_factory=list)
    required_files: list[RequiredFile] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def valid_step(self) -> Self:
        if self.candidate.version is None:
            raise ValueError("team steps require a published candidate")
        for names in (
            self.depends_on,
            self.allowed_tools or [],
            self.input_fields,
            self.output_fields,
            [f.name for f in self.required_files],
        ):
            if len(set(names)) != len(names):
                raise ValueError("duplicate requirement")
        return self


class TeamPolicy(Wire):
    mode: Literal["autonomous", "summary_only"] = "autonomous"
    budget: TeamBudget = Field(default_factory=TeamBudget)
    common_conditions: FieldNames = Field(default_factory=list)
    steps: list[TeamStep] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_graph(self) -> Self:
        if self.mode == "summary_only" and (self.steps or self.common_conditions):
            raise ValueError("summary cannot delegate")
        if len(set(self.common_conditions)) != len(self.common_conditions):
            raise ValueError("duplicate condition")
        graph = {s.key: s.depends_on for s in self.steps}
        if len(graph) != len(self.steps) or any(
            name not in graph for deps in graph.values() for name in deps
        ):
            raise ValueError("duplicate or missing step")
        tuple(TopologicalSorter(graph).static_order())
        return self


class AgentContent(Wire):
    name: Name
    responsibilities: str = Field(default="", max_length=2_000)
    instructions: str = Field(default="", max_length=12_000)
    input_description: str = Field(default="", max_length=4_000)
    output_description: str = Field(default="", max_length=4_000)
    model: ResourceRef | None = None
    connection: ConnectionRef | ResourceRef | None = None
    job_connection: ConnectionRef | None = Field(default=None, exclude_if=lambda value: value is None)
    tools: list[NativeRef | ToolRef] = Field(default_factory=list, max_length=32)
    skills: list[SkillRef] = Field(default_factory=list, max_length=32)
    candidates: list[ResourceRef] = Field(default_factory=list, max_length=32)
    team: TeamPolicy | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    limits: Limits = Field(default_factory=Limits)
    is_default: bool = False

    @field_validator("name")
    @classmethod
    def printable_name(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("invalid agent name")
        return value

    @field_validator(
        "responsibilities", "instructions", "input_description", "output_description"
    )
    @classmethod
    def usable_text(cls, value: str) -> str:
        if "\0" in value:
            raise ValueError("invalid definition text")
        return value

    @field_validator("model", "connection")
    @classmethod
    def published_dependency(cls, value: ResourceRef | None) -> ResourceRef | None:
        if value is not None and value.version is None:
            raise ValueError("model and connection references require a version")
        return value

    @model_validator(mode="after")
    def distinct_dependencies(self) -> Self:
        if self.team and any(
            step.candidate not in self.candidates for step in self.team.steps
        ):
            raise ValueError("step outside selected candidates")
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("duplicate tool name")
        if len(set(self.skills)) != len(self.skills) or len(
            set(self.candidates)
        ) != len(self.candidates):
            raise ValueError("duplicate dependency")
        return self

    def check_kind(self, kind: AgentKind) -> None:
        if self.job_connection and (kind != "native" or self.job_connection.origin == "package"):
            raise ValueError("jobs require a native expert and a published connection")
        if kind != "supervisor" and (self.is_default or self.candidates or self.team):
            raise ValueError("only a supervisor can be a default or have candidates")
        if kind == "external":
            if (
                self.model
                or self.tools
                or self.skills
                or self.limits.max_output_tokens is not None
            ):
                raise ValueError("invalid external agent settings")
        elif self.connection:
            raise ValueError("only an external agent can use a connection")


class CreateAgent(AgentContent):
    kind: AgentKind

    @model_validator(mode="after")
    def compatible_kind(self) -> Self:
        self.check_kind(self.kind)
        return self

    def new_content(self) -> AgentContent:
        doc = AgentContent.model_validate(self.model_dump(exclude={"kind"}))
        if self.kind == "supervisor" and doc.team is None:
            doc.team = TeamPolicy()
        return doc


class PermissionSummary(Wire):
    modalities: list[str] = Field(default_factory=list)
    writable_objects: list[str] = Field(default_factory=list)
    recipients: list[str] = Field(default_factory=list)
    external_targets: list[str] = Field(default_factory=list)
    unavailable: int = Field(default=0, ge=0)


class PackageSource(Wire, frozen=True):
    """Display metadata resolved from the authorized package release, never a binding."""

    origin: Literal["personal", "shared"]
    workspace_id: Id
    package_id: Id
    package_name: Name
    version: Version
    tool: Key

    @property
    def label(self) -> str:
        package = self.package_name
        if self.origin == "shared":
            package = f"空间共享 · {package} #{self.package_id}"
        return f"{package} · {self.tool}"

    @property
    def expert_label(self) -> str:
        return f"{self.label} · 单项专家"


class Option[Ref: ResourceRef | NativeRef | ToolRef | SkillRef](Wire):
    ref: Ref
    label: str = Field(min_length=1)
    package_source: PackageSource | None = Field(default=None, exclude_if=lambda value: value is None)
    kind: AgentKind | None = None
    purpose: str | None = Field(default=None, exclude_if=lambda v: v is None)
    protocol: Literal["A2A", "MCP"] | None = Field(default=None, exclude_if=lambda v: v is None)
    tool_names: list[str] = Field(
        default_factory=list, exclude_if=lambda names: not names
    )
    capabilities: list[str] = Field(default_factory=list)
    modalities: list[str] = Field(default_factory=list)
    writable_objects: list[str] = Field(default_factory=list)
    recipients: list[str] = Field(default_factory=list)
    external_targets: list[str] = Field(default_factory=list)


class AgentOptions(Wire):
    models: list[Option[ResourceRef]] = Field(default_factory=list)
    connections: list[Option[ConnectionRef] | Option[ResourceRef]] = Field(default_factory=list)
    tools: list[Option[NativeRef | ToolRef]] = Field(default_factory=list)
    skills: list[Option[SkillRef]] = Field(default_factory=list)
    candidates: list[Option[ResourceRef]] = Field(default_factory=list)

    @model_validator(mode="after")
    def category_matches_reference(self) -> Self:
        if any(item.ref.version is None for item in (*self.models, *self.connections)):
            raise ValueError(
                "model and connection options require a versioned resource"
            )
        if any(item.kind not in ("native", "external") for item in self.candidates):
            raise ValueError("invalid candidate option")
        return self


class AgentItem(Wire):
    id: Id
    name: str = Field(min_length=1)
    kind: AgentKind
    origin: Origin
    status: Literal["draft", "published"]
    can_edit: bool
    revision: Version | None = None
    version: Version | None = None

    @model_validator(mode="after")
    def consistent_state(self) -> Self:
        if self.status == "draft":
            valid = (
                self.origin in ("personal", "shared")
                and self.can_edit
                and self.revision is not None
                and self.version is None
            )
        else:
            valid = (
                not self.can_edit and self.revision is None and self.version is not None
            )
        if not valid:
            raise ValueError("invalid agent catalog state")
        return self


class DraftView(Wire):
    id: Id
    kind: AgentKind
    revision: Version
    content: AgentContent
    permissions: PermissionSummary

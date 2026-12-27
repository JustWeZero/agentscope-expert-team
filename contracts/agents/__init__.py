"""Catalog definitions and exact dependency references shared by drafts and releases."""

from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, field_validator, model_validator

from contracts.tasks import Id, Version, Wire
from contracts.tools.mcp import SkillRef, ToolRef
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
    timeout_seconds: Annotated[int, Field(ge=1, le=86_400)] | None = None


class AgentContent(Wire):
    name: Name
    responsibilities: str = Field(default="", max_length=2_000)
    instructions: str = Field(default="", max_length=12_000)
    input_description: str = Field(default="", max_length=4_000)
    output_description: str = Field(default="", max_length=4_000)
    model: ResourceRef | None = None
    connection: ResourceRef | None = None
    tools: list[NativeRef | ToolRef] = Field(default_factory=list, max_length=32)
    skills: list[SkillRef] = Field(default_factory=list, max_length=32)
    candidates: list[ResourceRef] = Field(default_factory=list, max_length=32)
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
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("duplicate tool name")
        if len(set(self.skills)) != len(self.skills) or len(
            set(self.candidates)
        ) != len(self.candidates):
            raise ValueError("duplicate dependency")
        return self

    def check_kind(self, kind: AgentKind) -> None:
        if kind != "supervisor" and (self.is_default or self.candidates):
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


class PermissionSummary(Wire):
    modalities: list[str] = Field(default_factory=list)
    writable_objects: list[str] = Field(default_factory=list)
    recipients: list[str] = Field(default_factory=list)
    external_targets: list[str] = Field(default_factory=list)
    unavailable: int = Field(default=0, ge=0)


class Option[Ref: ResourceRef | NativeRef | ToolRef | SkillRef](Wire):
    ref: Ref
    label: str = Field(min_length=1)
    kind: AgentKind | None = None
    capabilities: list[str] = Field(default_factory=list)
    modalities: list[str] = Field(default_factory=list)
    writable_objects: list[str] = Field(default_factory=list)
    recipients: list[str] = Field(default_factory=list)
    external_targets: list[str] = Field(default_factory=list)


class AgentOptions(Wire):
    models: list[Option[ResourceRef]] = Field(default_factory=list)
    connections: list[Option[ResourceRef]] = Field(default_factory=list)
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
                self.origin in ("personal","shared")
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

"""Atomic supervisor proposals. Server fields identify the issuing attempt."""

from typing import Annotated, Self

from pydantic import Field, FiniteFloat, model_validator

from app.results.selection import Pick
from contracts.agents import Name, ResourceRef
from contracts.tasks import Attempt, Counter, Key, Message, Version, Wire


class Index(Wire):
    index: Annotated[int, Field(ge=1, le=32)]


Reference = Index | Attempt
Scalar = Annotated[str, Field(max_length=32000)] | int | FiniteFloat | bool


class Step(Wire):
    key: Name
    candidate: ResourceRef
    instruction: Message
    reason: Message | None = None
    inputs: dict[Name, Scalar | Pick] = Field(default_factory=dict, max_length=32)
    start_after: list[Reference] = Field(default_factory=list, max_length=32)
    submit_after: list[Reference] = Field(default_factory=list, max_length=32)
    writes: list[Name] = Field(default_factory=list, max_length=32)
    replaces: Attempt | None = None

    @model_validator(mode="after")
    def distinct(self) -> Self:
        deps = [r.model_dump_json() for r in self.start_after + self.submit_after]
        if len(deps) != len(set(deps)) or len(self.writes) != len(set(self.writes)):
            raise ValueError("duplicate dependency or write")
        if self.candidate.version is None:
            raise ValueError("unpublished candidate")
        return self


class Proposal(Step):
    additional_steps: list[Step] = Field(default_factory=list, max_length=31)


class Batch(Proposal):
    action_id: Key
    revision_no: Version
    attempt_no: Version
    stop_epoch: Counter

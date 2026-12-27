"""Private scheduler protocol for direct execution."""

from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from contracts.tasks import ExecutionMessage, Id, ProtocolV1, Wire

Isolation = Literal["probe", "sandbox"]


class Hello(Wire):
    v: ProtocolV1
    capability: Literal["direct"]
    isolation: Isolation
    pool_id: UUID | None = None
    slot_id: UUID | None = None
    agent_ready: bool = False

    @model_validator(mode="after")
    def physical_slot(self):
        required = self.isolation == "sandbox"
        if self.agent_ready and not required:
            raise ValueError("expert requires Sandbox")
        if (self.pool_id is not None) != required or (
            self.slot_id is not None
        ) != required:
            raise ValueError("only Sandbox sessions require a physical slot")
        return self


class Welcome(Wire):
    holder: UUID
    token: str = Field(min_length=1, repr=False)
    interval: float = Field(gt=0, allow_inf_nan=False)


class Offer(Wire):
    message: ExecutionMessage
    lease_epoch: Id

    @field_validator("message")
    @classmethod
    def dispatch_only(cls, message: ExecutionMessage) -> ExecutionMessage:
        if message.action != "dispatch":
            raise ValueError("expected dispatch")
        return message


class Ticket(Wire):
    offer: Offer
    holder: UUID


class SandboxGrant(Wire):
    org_id: Id
    workspace_id: Id
    principal_id: Id
    conversation_id: Id
    instance_id: Id
    remaining: float = Field(gt=0, allow_inf_nan=False)

"""Private scheduler protocol for direct execution probes."""

from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from contracts.tasks import ExecutionMessage, Id, ProtocolV1, Wire


class Hello(Wire):
    v: ProtocolV1
    capability: Literal["direct"]
    isolation: Literal["probe"]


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

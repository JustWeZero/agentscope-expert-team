from dataclasses import dataclass
from typing import Literal

RemoteId = str | int
JobState = Literal["accepted", "running", "succeeded", "failed", "remote_cancelled"]
STATES = frozenset({"accepted", "running", "succeeded", "failed", "remote_cancelled"})


def valid_remote_id(value: object) -> bool:
    if type(value) is int:
        return -(2**63) <= value < 2**63
    return type(value) is str and 0 < len(value) <= 256 and value.isprintable() and bool(value.strip())


def matches_remote_id(value: object, expected: RemoteId) -> bool:
    return type(value) is type(expected) and value == expected


@dataclass(frozen=True)
class Status:
    remote_id: RemoteId
    state: JobState
    data: dict

    @classmethod
    def from_reply(
        cls,
        data: dict,
        operation_id: str,
        remote_id: RemoteId | None = None,
    ) -> "Status":
        state = data.get("state")
        identifier = data.get("id")
        if (
            data.get("operation_id") != operation_id
            or not valid_remote_id(identifier)
            or not isinstance(state, str)
            or state not in STATES
            or (remote_id is None and state != "accepted")
            or (remote_id is not None and not matches_remote_id(identifier, remote_id))
        ):
            raise ValueError("invalid job observation")
        return cls(identifier, state, data)

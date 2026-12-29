import json
from typing import Annotated

from pydantic import AfterValidator, Field, StrictInt, StrictStr

from contracts.jobs import valid_remote_id
from contracts.tasks import Id, Wire

BODY_LIMIT = 66 * 1024
TIME_WINDOW_SECONDS = 300
MAX_SEQUENCE = 2**63 - 1


def _text_id(value: str) -> str:
    if not valid_remote_id(value):
        raise ValueError("invalid remote job ID")
    return value


RemoteId = (
    Annotated[StrictInt, Field(ge=-(2**63), le=MAX_SEQUENCE)]
    | Annotated[StrictStr, Field(min_length=1, max_length=256), AfterValidator(_text_id)]
)


class Notification(Wire, frozen=True):
    operation_id: Id
    remote_id: RemoteId
    sequence: Annotated[StrictInt, Field(ge=1, le=MAX_SEQUENCE)]
    observation: dict | None = None


def _unique_object(pairs):
    output = {}
    for key, value in pairs:
        if key in output or "\0" in key:
            raise ValueError("invalid JSON field")
        output[key] = value
    return output


def _invalid_number(_):
    raise ValueError("invalid JSON number")


def decode(raw: bytes) -> Notification:
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_number)
    return Notification.model_validate(data)


def signing_input(connection_id: str, version: int, timestamp: str, body: bytes) -> bytes:
    return f"aet-job-callback-v1\n{connection_id}\n{version}\n{timestamp}\n".encode("ascii") + body

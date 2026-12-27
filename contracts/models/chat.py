"""Chat Completions function declarations and the private, ordered tool transcript."""

import json
from math import isfinite
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import Field, JsonValue

from contracts.tasks import Message

NAME = r"^[A-Za-z0-9_-]{1,64}$"
IDENTIFIER = r"^[A-Za-z0-9._:-]{1,160}$"
Name = Annotated[str, Field(pattern=NAME)]
CallId = Annotated[str, Field(pattern=IDENTIFIER)]


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def _finite(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError("non-finite number")
    return number


def parse_json(value):
    """Use identical JSON rules on first receipt and on the way back to the model."""
    return json.loads(
        value, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite
    )


class Definition(TypedDict):
    name: Name
    description: Message
    parameters: dict[str, JsonValue]
    strict: NotRequired[bool]


class Tool(TypedDict):
    type: Literal["function"]
    function: Definition


class Invocation(TypedDict):
    name: Name
    arguments: Message


class Call(TypedDict):
    id: CallId
    type: Literal["function"]
    function: Invocation


class Assistant(TypedDict):
    role: Literal["assistant"]
    content: str | None
    tool_calls: Annotated[list[Call], Field(min_length=1, max_length=64)]


class Result(TypedDict):
    role: Literal["tool"]
    tool_call_id: CallId
    content: Message


Exchange = Annotated[Assistant | Result, Field(discriminator="role")]


def check_pairs(messages: tuple[Exchange, ...], names: set[str]):
    """A call and all of its results are one indivisible group."""
    seen = set()
    items = iter(messages)
    for item in items:
        if item["role"] != "assistant":
            raise ValueError("orphan tool result")
        for call in item["tool_calls"]:
            if call["function"]["name"] not in names:
                raise ValueError("undeclared tool")
            if call["id"] in seen:
                raise ValueError("duplicate call id")
            seen.add(call["id"])
            if type(parse_json(call["function"]["arguments"])) is not dict:
                raise ValueError("expected an arguments object")
            result = next(items, None)
            if not result or result.get("tool_call_id") != call["id"]:
                raise ValueError("unpaired tool call")

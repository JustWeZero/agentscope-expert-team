"""Strict Chat Completions SSE to AgentScope public response blocks."""

import json
import re
from time import perf_counter

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from contracts.models import Blocked


def identifier(value, secret):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9._:-]{1,160}", value)
        or secret in value
    ):
        raise Blocked("invalid_identifier")
    return value


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Blocked("invalid_stream")
    return obj


def reject(_):
    raise Blocked("invalid_stream")


async def events(response):
    """Only complete UTF-8 SSE records. Ignore heartbeat comments."""
    pending = b""
    total = 0
    lines = []
    async for part in response.aiter_raw():
        total += len(part)
        if total > 4 * 1024 * 1024:
            raise Blocked("response_too_large")
        pending += part
        *complete, pending = pending.split(b"\n")
        for raw in complete:
            line = raw.removesuffix(b"\r").decode("utf8")
            if not line:
                if lines:
                    yield "\n".join(lines)
                    lines = []
            elif line.startswith("data:"):
                lines.append(line[5:].lstrip(" "))
            elif not line.startswith(":"):
                raise Blocked("invalid_stream")


class Stream:
    def __init__(self, model, secret):
        self.model = model
        self.secret = secret
        self.generation = None
        self.text = ""
        self.pending = ""
        self.tools = {}
        self.usage = None
        self.finish = None
        self.start = perf_counter()

    def _tool(self, tool):
        idx = tool["index"]
        fn = tool["function"]
        if (
            type(idx) is not int
            or not (0 <= idx < 64)
            or tool.get("type", "function") not in ("function", None)
        ):
            raise Blocked("invalid_tool")
        if idx not in self.tools:
            key = identifier(tool["id"], self.secret)
            name = identifier(fn["name"], self.secret)
            if any(block.id == key for block in self.tools.values()):
                raise Blocked("invalid_tool")
            self.tools[idx] = ToolCallBlock(id=key, name=name, input="")
        block = self.tools[idx]
        if tool.get("id") not in (None, block.id) or fn.get("name") not in (
            None,
            block.name,
        ):
            raise Blocked("invalid_tool")
        block.input += fn.get("arguments", "")
        if self.secret in block.input:
            raise Blocked("sensitive_response")

    def ingest(self, line):
        item = json.loads(line, object_pairs_hook=unique, parse_constant=reject)
        if "error" in item or item["model"] != self.model:
            raise Blocked("unexpected_source")
        generation = identifier(item["id"], self.secret)
        if self.generation is not None and generation != self.generation:
            raise Blocked("mixed_generation")
        self.generation = generation
        choices = item["choices"]
        if not isinstance(choices, list):
            raise Blocked("invalid_stream")
        if (usage := item.get("usage")) is not None:
            a, b = usage["prompt_tokens"], usage["completion_tokens"]
            if (
                self.usage
                or not all(type(n) is int and 0 <= n < 2**63 for n in (a, b))
                or usage.get("total_tokens", a + b) != a + b
            ):
                raise Blocked("invalid_usage")
            self.usage = ChatUsage(
                input_tokens=a, output_tokens=b, time=perf_counter() - self.start
            )
        if not choices and usage is not None:
            if not self.finish:
                raise Blocked("missing_finish")
            return None
        if (
            self.finish
            or len(choices) != 1
            or choices[0]["index"] != 0
            or type(choices[0]["index"]) is not int
        ):
            raise Blocked("invalid_stream")
        choice = choices[0]
        delta = choice["delta"]
        if (
            delta.get("refusal")
            or delta.get("role") not in (None, "assistant")
            or delta.get("function_call")
        ):
            raise Blocked("refused")
        part = delta.get("content")
        if part is not None and not isinstance(part, str):
            raise Blocked("invalid_stream")
        if part:
            self.text += part
            # A provider might reflect Authorization across SSE fragments. Hold back
            # every suffix that could still grow into the credential.
            part = self.pending + part
            if self.secret in part:
                raise Blocked("sensitive_response")
            self.pending = ""
            for n in range(min(len(self.secret) - 1, len(part)), 0, -1):
                if part.endswith(self.secret[:n]):
                    self.pending, part = part[-n:], part[:-n]
                    break
        for tool in delta.get("tool_calls") or []:
            self._tool(tool)
        finish = choice.get("finish_reason")
        if finish not in (None, "stop", "tool_calls"):
            raise Blocked(
                {"length": "length", "content_filter": "filtered"}.get(
                    finish, "unsupported_finish"
                )
            )
        if usage is not None and not finish:
            raise Blocked("invalid_usage")
        self.finish = finish
        if part:
            return ChatResponse(
                id=generation, is_last=False, content=[TextBlock(id="text", text=part)]
            )
        return None

    def complete(self):
        if not self.finish:
            raise Blocked("missing_finish")
        if (self.finish == "tool_calls") != bool(self.tools) or not (
            self.tools or self.text.strip()
        ):
            raise Blocked("incomplete")
        content = [TextBlock(id="text", text=self.text)] if self.text else []
        for idx in range(len(self.tools)):
            block = self.tools[idx]
            if not isinstance(
                json.loads(
                    block.input, object_pairs_hook=unique, parse_constant=reject
                ),
                dict,
            ):
                raise Blocked("invalid_tool")
            content.append(block)
        return ChatResponse(
            id=self.generation, is_last=True, content=content, usage=self.usage
        )

"""Strict Chat Completions SSE to AgentScope public response blocks."""

import re
from time import perf_counter

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.model import ChatResponse, ChatUsage

from contracts.models import Blocked
from contracts.models.chat import IDENTIFIER, NAME, parse_json

MAX_BYTES = 4 * 1024 * 1024


def check_argument(value, secret):
    if isinstance(value, str):
        if secret in value:
            raise Blocked("sensitive_response")
        if "\0" in value:
            raise Blocked("invalid_tool")
        value.encode("utf8")
    if isinstance(value, dict):
        for k, v in value.items():
            check_argument(k, secret)
            check_argument(v, secret)
    elif isinstance(value, list):
        for item in value:
            check_argument(item, secret)


async def bounded(response):
    total = 0
    async for part in response.aiter_raw():
        total += len(part)
        if total > MAX_BYTES:
            raise Blocked("response_too_large")
        yield part


def identifier(value, secret):
    if (
        not isinstance(value, str)
        or not re.fullmatch(IDENTIFIER, value)
        or secret in value
    ):
        raise Blocked("invalid_identifier")
    return value


async def events(response, *, named=False):
    """Only complete UTF-8 SSE records. Ignore heartbeat comments."""
    pending = b""
    lines = []
    event = None
    async for part in bounded(response):
        pending += part
        *complete, pending = pending.split(b"\n")
        for raw in complete:
            line = raw.removesuffix(b"\r").decode("utf8")
            if not line:
                if lines:
                    yield event, "\n".join(lines)
                    lines = []
                event = None
            elif line.startswith("data:"):
                lines.append(line[5:].lstrip(" "))
            elif named and line.startswith("event:") and event is None:
                event = line[6:].strip()
            elif not line.startswith(":"):
                raise Blocked("invalid_stream")


class Stream:
    def __init__(self, model, secret, *, used_ids=()):
        self.model = model
        self.secret = secret
        self.generation = None
        self.text = ""
        self.pending = ""
        self.reasoning_delta = ""
        self.reasoning_pending = ""
        self.reasoning_bytes = 0
        self.combined_pending = ""
        self.tools = {}
        self.call_ids = set(used_ids)
        self.usage = None
        self.finish = None
        self.start = perf_counter()

    @property
    def started(self):
        return bool(self.text or self.tools)

    def _tool(self, tool):
        if not isinstance(tool, dict) or not isinstance(tool.get("function"), dict):
            raise Blocked("invalid_tool")
        idx = tool.get("index")
        fn = tool["function"]
        fragment = fn.get("arguments", "")
        if (
            type(idx) is not int
            or not (0 <= idx < 64)
            or tool.get("type", "function") not in ("function", None)
            or not isinstance(fragment, str)
        ):
            raise Blocked("invalid_tool")
        if idx not in self.tools:
            key = identifier(tool.get("id"), self.secret)
            name = identifier(fn.get("name"), self.secret)
            if not re.fullmatch(NAME, name) or key in self.call_ids:
                raise Blocked("invalid_tool")
            self.call_ids.add(key)
            self.tools[idx] = ToolCallBlock(id=key, name=name, input="")
        block = self.tools[idx]
        if tool.get("id") not in (None, block.id) or fn.get("name") not in (
            None,
            block.name,
        ):
            raise Blocked("invalid_tool")
        if len(block.input) + len(fragment) > 32000:
            raise Blocked("response_too_large")
        block.input += fragment
        if self.secret in block.input:
            raise Blocked("sensitive_response")

    def ingest(self, line):
        return self._ingest(parse_json(line))

    def document(self, data):
        item = parse_json(data.decode("utf8"))
        (choice,) = item["choices"]
        if "delta" in choice or choice["message"]["role"] != "assistant":
            raise Blocked("invalid_stream")
        if not choice.get("finish_reason"):
            raise Blocked("missing_finish")
        message = choice.pop("message")
        for index, tool in enumerate(message.get("tool_calls") or []):
            if "index" in tool or tool["type"] != "function":
                raise Blocked("invalid_tool")
            tool["index"] = index
        choice["delta"] = message
        self._ingest(item)
        return self.complete()

    def _safe(self, pending, part):
        # Hold any suffix that could still become the bearer credential.
        data = pending + part
        if self.secret in data:
            raise Blocked("sensitive_response")
        for n in range(min(len(self.secret) - 1, len(data)), 0, -1):
            if data.endswith(self.secret[:n]):
                return data[:-n], data[-n:]
        return data, ""

    def _usage(self, usage, input_field, output_field):
        a, b = usage[input_field], usage[output_field]
        if (
            self.usage
            or not all(type(n) is int and 0 <= n < 2**63 for n in (a, b))
            or type(usage.get("total_tokens", a + b)) is not int
            or usage.get("total_tokens", a + b) != a + b
        ):
            raise Blocked("invalid_usage")

        def detail(field, key, maximum):
            values = usage.get(field + "_details")
            if values is None:
                return None
            if not isinstance(values, dict):
                raise Blocked("invalid_usage")
            value = values.get(key)
            if value is not None and (
                type(value) is not int or not 0 <= value <= maximum
            ):
                raise Blocked("invalid_usage")
            return value

        cached = detail(input_field, "cached_tokens", a)
        reasoning = detail(output_field, "reasoning_tokens", b)
        estimated = usage.get("estimated", False)
        if type(estimated) is not bool:
            raise Blocked("invalid_usage")
        self.usage = ChatUsage(
            input_tokens=a,
            output_tokens=b,
            time=perf_counter() - self.start,
            cache_input_tokens=cached or 0,
            metadata={"cached": cached, "reasoning": reasoning, "estimated": estimated},
        )

    def _ingest(self, item):
        self.reasoning_delta = ""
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
            self._usage(usage, "prompt_tokens", "completion_tokens")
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
        reasoning = delta.get("reasoning")
        alternate = delta.get("reasoning_content")
        if any(
            v is not None and not isinstance(v, str) for v in (reasoning, alternate)
        ):
            raise Blocked("invalid_stream")
        if reasoning and alternate and reasoning != alternate:
            raise Blocked("invalid_stream")
        reasoning = reasoning or alternate or ""
        if reasoning:
            self.reasoning_bytes += len(reasoning.encode("utf8"))
            if self.reasoning_bytes > 128000 or "\0" in reasoning:
                raise Blocked("invalid_stream")
            self.reasoning_delta, self.reasoning_pending = self._safe(
                self.reasoning_pending, reasoning
            )
        if self.reasoning_bytes and (reasoning or part):
            _, self.combined_pending = self._safe(
                self.combined_pending, reasoning + (part or "")
            )
        if part:
            self.text += part
            part, self.pending = self._safe(self.pending, part)
            if not self.reasoning_bytes:
                self.combined_pending = self.pending
        # The UI always places reasoning before the answer, even when the
        # upstream alternates fields or sends the answer first.
        if self.reasoning_pending and self.secret in (
            self.reasoning_pending + self.text[: len(self.secret) - 1]
        ):
            raise Blocked("sensitive_response")
        tools = delta.get("tool_calls")
        if tools is not None and not isinstance(tools, list):
            raise Blocked("invalid_tool")
        for tool in tools or []:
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
        if finish:
            self.reasoning_delta += self.reasoning_pending
            self.reasoning_pending = ""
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
        if set(self.tools) != set(range(len(self.tools))):
            raise Blocked("invalid_tool")
        for idx in range(len(self.tools)):
            block = self.tools[idx]
            args = parse_json(block.input)
            if not isinstance(args, dict):
                raise Blocked("invalid_tool")
            check_argument(args, self.secret)
            content.append(block)
        return ChatResponse(
            id=self.generation, is_last=True, content=content, usage=self.usage
        )

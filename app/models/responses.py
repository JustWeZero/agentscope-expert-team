"""Stateless Responses input and strict output reconciliation for the gateway."""

from agentscope.message import TextBlock
from agentscope.model import ChatResponse

from app.models.stream import Stream, identifier
from contracts.models import Blocked
from contracts.models.chat import parse_json


def payload(chat, effort):
    items = []
    for message in chat["messages"]:
        if message["role"] == "tool":
            items.append({
                "type": "function_call_output", "call_id": message["tool_call_id"],
                "output": message["content"],
            })
            continue
        if message["content"] is not None:
            content = message["content"]
            if isinstance(content, list):
                content = [
                    {"type": "input_text", "text": part["text"]}
                    if part["type"] == "text"
                    else {"type": "input_image", "image_url": part["image_url"]["url"]}
                    for part in content
                ]
            items.append({"role": message["role"], "content": content})
        for call in message.get("tool_calls", ()):
            items.append({"type": "function_call", "call_id": call["id"], **call["function"]})
    body = {"model": chat["model"], "stream": chat["stream"], "store": False, "input": items}
    if "tools" in chat:
        body["tools"] = [{"type": "function", **tool["function"]} for tool in chat["tools"]]
    if "temperature" in chat:
        body["temperature"] = chat["temperature"]
    if "max_tokens" in chat:
        body["max_output_tokens"] = chat["max_tokens"]
    if effort != "default":
        body["reasoning"] = {"effort": "none" if effort == "off" else effort}
    return body


def text_part(part):
    if part["type"] != "output_text" or not isinstance(part["text"], str):
        raise Blocked("refused")
    return part["text"]


class Responses(Stream):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.items = []
        self.closed = set()
        self.finished_parts = set()
        self.sequence = None

    @property
    def started(self):
        return bool(self.text or self.items and self.items[-1]["type"] == "function_call")

    def _source(self, response):
        generation = identifier(response["id"], self.secret)
        if self.generation is not None and generation != self.generation:
            raise Blocked("mixed_generation")
        if response["model"] != self.model or response.get("error"):
            raise Blocked("unexpected_source")
        self.generation = generation
        if response.get("incomplete_details") or response["status"] == "incomplete":
            reason = (response.get("incomplete_details") or {}).get("reason")
            raise Blocked({"max_output_tokens": "length", "content_filter": "filtered"}.get(
                reason, "incomplete"
            ))

    def _item(self, raw, *, added=False):
        kind = raw["type"]
        default = "in_progress" if added else "completed"
        if raw.get("status", default) != default:
            raise Blocked("incomplete")
        item = {"type": kind, "id": identifier(raw["id"], self.secret)}
        if kind == "function_call":
            if not isinstance(raw["arguments"], str) or (added and raw["arguments"]):
                raise Blocked("invalid_tool")
            item.update(call_id=identifier(raw["call_id"], self.secret),
                        name=raw["name"], arguments=raw["arguments"])
        elif kind == "message":
            if raw["role"] != "assistant" or not isinstance(raw["content"], list):
                raise Blocked("invalid_stream")
            item["content"] = [text_part(part) for part in raw["content"]]
            if added and item["content"]:
                raise Blocked("invalid_stream")
        elif kind != "reasoning":
            raise Blocked("invalid_tool")
        return item

    def _final(self, response, *, streaming):
        self._source(response)
        if response["status"] != "completed" or not isinstance(response["output"], list):
            raise Blocked("missing_finish")
        output = [self._item(item) for item in response["output"]]
        if len({item["id"] for item in output}) != len(output):
            raise Blocked("invalid_identifier")
        if streaming and (len(self.closed) != len(self.items) or self.items != output):
            raise Blocked("incomplete")
        text = "".join(part for item in output for part in item.get("content", ()))
        if streaming and self.text != text:
            raise Blocked("incomplete")
        self._safe("", text)
        self.text = text
        for item in output:
            if item["type"] == "function_call":
                self._tool({
                    "index": len(self.tools), "id": item["call_id"],
                    "function": {"name": item["name"], "arguments": item["arguments"]},
                })
        if response.get("usage") is not None:
            self._usage(response["usage"], "input_tokens", "output_tokens")
        self.finish = "tool_calls" if self.tools else "stop"
        return self.complete()

    def document(self, data):
        return self._final(parse_json(data.decode("utf8")), streaming=False)

    def ingest(self, line, event=None):
        data = parse_json(line)
        kind = data["type"]
        if event is not None and event != kind:
            raise Blocked("invalid_stream")
        sequence = data.get("sequence_number")
        if sequence is not None or self.sequence is not None:
            if type(sequence) is not int or sequence < 0 or (
                self.sequence is not None and sequence != self.sequence + 1
            ):
                raise Blocked("invalid_stream")
            self.sequence = sequence
        if kind == "response.created":
            if self.generation is not None:
                raise Blocked("mixed_generation")
            self._source(data["response"])
            if data["response"]["status"] not in ("queued", "in_progress"):
                raise Blocked("invalid_stream")
        if self.generation is None:
            raise Blocked("missing_finish")
        if data.get("response_id", self.generation) != self.generation:
            raise Blocked("mixed_generation")
        if kind == "response.created":
            return
        if kind in ("response.in_progress", "response.incomplete", "response.failed"):
            self._source(data["response"])
            if kind != "response.in_progress" or data["response"]["status"] != "in_progress":
                raise Blocked("incomplete")
            return
        if kind == "response.completed":
            return self._final(data["response"], streaming=True)
        index = data["output_index"]
        if type(index) is not int or index < 0 or index in self.closed:
            raise Blocked("invalid_stream")
        if kind == "response.output_item.added":
            if index != len(self.items):
                raise Blocked("invalid_stream")
            self.items.append(self._item(data["item"], added=True))
            return
        if index >= len(self.items):
            raise Blocked("invalid_stream")
        item = self.items[index]
        if kind == "response.output_item.done":
            if self._item(data["item"]) != item:
                raise Blocked("invalid_tool" if item["type"] == "function_call" else "invalid_stream")
            self.closed.add(index)
            return
        if data["item_id"] != item["id"]:
            raise Blocked("invalid_identifier")
        if item["type"] == "function_call":
            return self._arguments(index, item, data)
        if item["type"] == "reasoning" and kind.startswith("response.reasoning_"):
            return
        return self._content(index, item, data)

    def _arguments(self, index, item, data):
        if (
            data.get("name", item["name"]) != item["name"]
            or data.get("call_id", item["call_id"]) != item["call_id"]
            or (index, None) in self.finished_parts
        ):
            raise Blocked("invalid_tool")
        if data["type"] == "response.function_call_arguments.delta":
            item["arguments"] += data["delta"]
            if len(item["arguments"]) > 32000:
                raise Blocked("response_too_large")
        elif (
            data["type"] == "response.function_call_arguments.done"
            and data["arguments"] == item["arguments"]
        ):
            self.finished_parts.add((index, None))
        else:
            raise Blocked("invalid_tool")

    def _content(self, index, item, data):
        kind = data["type"]
        pos = data["content_index"]
        if type(pos) is not int or pos < 0:
            raise Blocked("invalid_stream")
        parts = item["content"]
        if kind == "response.content_part.added":
            if pos != len(parts) or text_part(data["part"]):
                raise Blocked("invalid_stream")
            parts.append("")
        elif pos >= len(parts):
            raise Blocked("invalid_stream")
        elif kind == "response.output_text.delta" and (index, pos) not in self.finished_parts:
            parts[pos] += data["delta"]
            self.text += data["delta"]
            part, self.pending = self._safe(self.pending, data["delta"])
            if part:
                return ChatResponse(
                    id=self.generation, is_last=False, content=[TextBlock(id="text", text=part)]
                )
        elif kind == "response.output_text.done" and parts[pos] == data["text"]:
            self.finished_parts.add((index, pos))
        elif kind != "response.content_part.done" or parts[pos] != text_part(data["part"]):
            raise Blocked("invalid_stream")

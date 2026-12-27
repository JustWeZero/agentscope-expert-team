"""Verify the untrusted agent's entire reply against the platform transcript."""

import json
from typing import Literal

from agentscope.event import ReplyEndEvent, RequireExternalExecutionEvent
from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock
from agentscope.state import AgentState

from app.checkpoints import Pending, State
from contracts.models.chat import parse_json
from contracts.tasks import Message, Wire


class Candidate(Wire):
    kind: Literal["candidate"]
    text: str
    reply_id: str
    agent_state: dict
    event: dict


class Feedback(Wire):
    kind: Literal["model"]
    message: Message
    reply_id: str
    agent_state: dict
    consumed: list[str]


def _require(condition):
    if not condition:
        raise ValueError("agent reply does not match platform transcript")


def _verify(raw, reply_id, name, message, transcript):
    """AgentScope keeps all inference rounds as blocks in ONE assistant message."""
    agent = AgentState.model_validate(raw)
    user, assistant = agent.context
    (question,) = user.content
    _require(
        agent.model_dump(mode="json") == raw
        and agent
        == AgentState(
            session_id=agent.session_id,
            context=agent.context,
            reply_context=agent.reply_context,
        )
        and not agent.reply_context.structured_schema
        and not agent.reply_context.structured_output
        and user.name == user.role == "user"
        and isinstance(question, TextBlock)
        and question.text == message
        and reply_id == agent.reply_id == assistant.id
        and user.id != reply_id
        and assistant.name == name
        and assistant.role == "assistant"
        and all(not m.metadata and m.structured_output is None for m in agent.context)
    )
    _require(bool(transcript))
    results = {}
    pending = []
    blocks = iter(assistant.content)
    for i, item in enumerate(transcript):
        # A P1-15b generation may request exactly one external operation.
        if i % 2:
            (call,) = transcript[i - 1]["tool_calls"]
            block = next(blocks, None)
            _require(
                item["role"] == "tool"
                and isinstance(block, ToolResultBlock)
                and block.id == item["tool_call_id"] == call["id"]
                and block.name == call["function"]["name"]
                and block.output == item["content"]
                and block.state == "success"
                and not block.metadata
            )
            results[block.id] = block.output
            continue
        _require(item["role"] == "assistant")
        if item["content"]:
            block = next(blocks, None)
            _require(isinstance(block, TextBlock) and block.text == item["content"])
        if not item.get("tool_calls"):
            _require(
                i == len(transcript) - 1
                and isinstance(item["content"], str)
                and item["content"].strip()
            )
            continue
        (call,) = item["tool_calls"]
        fn = call["function"]
        args = parse_json(fn["arguments"])
        block = next(blocks, None)
        awaiting = i == len(transcript) - 1
        # AgentScope emits a new JSON string, including its own whitespace.
        # Never substitute it for the vendor's original wire arguments.
        _require(
            isinstance(args, dict)
            and call["type"] == "function"
            and isinstance(block, ToolCallBlock)
            and block.id == call["id"]
            and block.id not in results
            and block.name == fn["name"]
            and block.input == json.dumps(args, ensure_ascii=False, allow_nan=False)
            and block.state == ("submitted" if awaiting else "finished")
            and not block.suggested_rules
        )
        if awaiting:
            pending.append(block)
    generations = sum(item["role"] == "assistant" for item in transcript)
    _require(
        next(blocks, None) is None
        and agent.get_unfinished_tool_calls(name) == pending
        and agent.get_awaiting_tool_calls(name) == pending
        and agent.cur_iter == generations - len(pending)
    )
    return agent, pending, results


def _continuity(agent, previous, exchanges):
    """Only a saved receipt for this exact pending call can advance the reply."""
    (call,) = previous.pending
    before = AgentState.model_validate(previous.agent_state)
    _require(
        agent.session_id == before.session_id
        and agent.reply_id == previous.reply_id == before.reply_id
        and agent.context[0] == before.context[0]
        and list(exchanges[:-1]) == previous.context["transcript"]
        and exchanges[-1]["tool_call_id"] == call.id
        and previous.receipts == {call.id: exchanges[-1]["content"]}
    )


def verify_feedback(reply, previous, transcript):
    """Verify the consumed result before releasing the next model request."""
    feedback = Feedback.model_validate(reply)
    agent, pending, results = _verify(
        feedback.agent_state,
        feedback.reply_id,
        previous.agent_name,
        feedback.message,
        transcript,
    )
    _continuity(agent, previous, transcript)
    _require(
        not pending
        and feedback.consumed == list(previous.receipts)
        and results == previous.results | previous.receipts
    )


def verified_turn(
    candidate, expert, request_id, message, transcript, watermark, source, previous=None
):
    reply = Candidate.model_validate(candidate)
    agent, pending, results = _verify(
        reply.agent_state, reply.reply_id, expert.name, message, transcript
    )
    last = transcript[-1]
    _require(last["role"] == "assistant" and reply.text == (last["content"] or ""))
    if previous is None:
        _require(len(transcript) == 1)
    else:
        _continuity(agent, previous, transcript[:-1])
        _require(results == previous.results | previous.receipts)
    if pending:
        event = RequireExternalExecutionEvent.model_validate(reply.event)
        _require(event.tool_calls == pending)
    else:
        event = ReplyEndEvent.model_validate(reply.event)
        _require(
            event.finished_reason == "completed"
            and event.error is None
            and event.session_id == agent.session_id
        )
    _require(
        event.model_dump(mode="json") == reply.event
        and event.reply_id == agent.reply_id
        and not event.metadata
    )
    return State(
        agent_state=reply.agent_state,
        agent_name=expert.name,
        reply_id=reply.reply_id,
        context={"request_id": str(request_id), "transcript": list(transcript)},
        results=results,
        pending=[
            Pending(id=c.id, name=c.name, input=c.input, source=source) for c in pending
        ],
        watermark=watermark,
    )


def last_assistant(state: State):
    """Recheck the serialized transcript before sealing the model receipt."""
    items = state.context["transcript"]
    raw = state.agent_state
    _, pending, results = _verify(
        raw,
        state.reply_id,
        state.agent_name,
        raw["context"][0]["content"][0]["text"],
        items,
    )
    _require(
        items[-1]["role"] == "assistant"
        and results == state.results
        and [(p.id, p.name, p.input) for p in pending]
        == [(p.id, p.name, p.input) for p in state.pending]
    )
    return items[-1]

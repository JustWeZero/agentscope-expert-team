"""Disposable P1-01 probe. Only the model output and incoming receipts are fixtures."""

import hashlib
import json
import os
from time import perf_counter_ns
from typing import ClassVar

from agentscope import __version__
from agentscope.agent import Agent
from agentscope.credential import OpenAICredential
from agentscope.event import (
    ExternalExecutionResultEvent,
    RequireExternalExecutionEvent,
    ToolResultEndEvent,
)
from agentscope.formatter import OpenAIChatFormatter
from agentscope.message import (
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
    UserMsg,
)
from agentscope.model import ChatModelBase, ChatResponse
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.state import AgentState
from agentscope.tool import AskUser, AskUserMetadata, AskUserParams, ToolBase, Toolkit

VERSION = "2.0.13"
assert __version__ == VERSION
QUESTION = "选择哪个区域？"
PARAMS = AskUserParams(
    questions=[
        {
            "header": "区域",
            "question": QUESTION,
            "options": [
                {"label": "东区", "description": "东部区域"},
                {"label": "西区", "description": "西部区域"},
            ],
        }
    ]
)
ANSWERS = {"A": "value-17", "B": "value-94", "Q": "东区"}
INPUTS = {"A": {"key": "first"}, "B": {"key": "second"}, "Q": PARAMS.model_dump()}


class Lookup(ToolBase):
    name = "Lookup"
    description = "Synthetic read-only external lookup"
    input_schema: ClassVar[dict] = {
        "type": "object",
        "properties": {"key": {"type": "string"}},
        "required": ["key"],
    }
    is_concurrency_safe = True
    is_read_only = True
    is_external_tool = True

    async def check_permissions(self, tool_input, context):
        return PermissionDecision(behavior=PermissionBehavior.ALLOW, message="Synthetic lookup only")


def tool(key):
    return AskUser.name if key == "Q" else Lookup.name


def results(messages):
    return [b for m in messages for b in m.content if isinstance(b, ToolResultBlock)]


class Fixture(ChatModelBase):
    def __init__(self):
        super().__init__(
            OpenAICredential(api_key="unused-fixture"), "fixture", ChatModelBase.Parameters(), stream=False
        )
        self.formatter = OpenAIChatFormatter()
        self.seen = []

    async def count_tokens(self, messages, tools=None):
        return 10

    async def __call__(self, messages, **kwargs):
        received = [(b.id, b.output) for b in results(messages)]
        self.seen.append(received)
        if received:
            content = [TextBlock(text="已收到全部结果")]
        else:
            content = [
                ToolCallBlock(id=k, name=tool(k), input=json.dumps(v, ensure_ascii=False))
                for k, v in INPUTS.items()
            ]
        return ChatResponse(content=content, is_last=True)


def build(state):
    return Agent(
        "expert", "Run the fixture.", Fixture(), toolkit=Toolkit(tools=[Lookup(), AskUser()]), state=state
    )


def receipt(rid, keys):
    return ExternalExecutionResultEvent(
        reply_id=rid,
        execution_results=[
            ToolResultBlock(
                id=k,
                name=tool(k),
                output=ANSWERS[k],
                state=ToolResultState.SUCCESS,
                metadata={"answers": [{"question": QUESTION, "selected": ["东区"]}]} if k == "Q" else {},
            )
            for k in keys
        ],
    )


async def stream(agent, event, log):
    async for item in agent.reply_stream(event):
        log.append((perf_counter_ns(), item))


def view(state):
    message = state.get_reply_message("expert")
    assert message.id == state.reply_id
    waiting = state.get_awaiting_tool_calls("expert")
    assert waiting == state.get_unfinished_tool_calls("expert")
    assert bool(waiting) == state.has_awaiting_tool_calls("expert")
    return {
        "reply_id": state.reply_id,
        "session_id": state.session_id,
        "messages": [[type(m).__name__, m.id] for m in state.context],
        "blocks": [
            [type(b).__name__, b.id, b.name, type(b.state).__name__, getattr(b.state, "value", b.state)]
            for b in message.content
            if isinstance(b, (ToolCallBlock, ToolResultBlock))
        ],
        "pending": [b.id for b in waiting],
        "count": len(waiting),
        "results": [[b.id, b.output] for b in results([message])],
    }


def roundtrip(state):
    before = view(state)
    raw = state.model_dump_json().encode()
    copy = AgentState.model_validate_json(raw)
    after = view(copy)
    assert json.loads(raw) == json.loads(copy.model_dump_json())
    assert {k: v for k, v in before.items() if k != "blocks"} == {
        k: v for k, v in after.items() if k != "blocks"
    }
    for old, new in zip(before["blocks"], after["blocks"], strict=True):
        assert old[:3] == new[:3] and old[4] == new[4]
        assert old[3] in ("str", "ToolCallState", "ToolResultState") and new[3] == "str"
    return raw, {"before": before, "after": after}


def expect(state, rid, done):
    v = view(state)
    assert v["reply_id"] == rid
    assert v["pending"] == [k for k in INPUTS if k not in done]
    assert v["results"] == [[k, ANSWERS[k]] for k in done]
    calls = [b for b in state.get_reply_message("expert").content if isinstance(b, ToolCallBlock)]
    assert [b.id for b in calls] == list(INPUTS)
    for b in calls:
        assert b.name == tool(b.id) and json.loads(b.input) == INPUTS[b.id]
        assert b.state == ("finished" if b.id in done else "submitted")
    for b in results(state.context):
        assert b.name == tool(b.id) and b.state == "success"


def item(call):
    return {
        "id": call.id,
        "name": call.name,
        "input": call.input,
        "source": "user-1" if call.name == AskUser.name else "lookup-peer",
    }


def checklist(rid, pending):
    return {"format": 1, "agentscope": VERSION, "reply_id": rid, "pending": pending}


def validate(state, ledger):
    if ledger != checklist(state.reply_id, [item(b) for b in state.get_awaiting_tool_calls("expert")]):
        raise ValueError("checklist mismatch or incompatible version")


def signature(block):
    return block.model_dump(mode="json", include={"id", "name", "output", "state", "metadata"})


def screen(state, ledger, event, source):
    validate(state, ledger)
    if event.reply_id != ledger["reply_id"]:
        raise ValueError("wrong reply")
    pending = {it["id"]: it for it in ledger["pending"]}
    completed = results([state.get_reply_message("expert")])
    known = {b.id: signature(b) for b in completed}
    if (
        len(known) != len(completed)
        or len(pending) != len(ledger["pending"])
        or known.keys() & pending.keys()
    ):
        raise ValueError("ambiguous call")
    accepted = []
    for b in event.execution_results:
        if b.state != "success" or source != ("user-1" if b.name == AskUser.name else "lookup-peer"):
            raise ValueError("unexpected source or receipt state")
        if b.id in known:
            if known[b.id] != signature(b):
                raise ValueError("conflicting receipt")
            continue
        entry = pending.get(b.id)
        if not entry or (b.name, source) != (entry["name"], entry["source"]):
            raise ValueError("unmatched call, tool or source")
        if b.name == AskUser.name:
            questions = AskUserParams.model_validate_json(entry["input"]).questions
            answers = AskUserMetadata.model_validate(b.metadata).answers
            if [a.question for a in answers] != [q.question for q in questions]:
                raise ValueError("different question")
        known[b.id] = signature(b)
        accepted.append(b)
    return event.model_copy(update={"execution_results": accepted}) if accepted else None


def fingerprint(raw):
    return {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def save(path, raw):
    with path.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    return fingerprint(raw)


def events(log):
    return [{"at_ns": t, "event": e.model_dump(mode="json")} for t, e in log]


async def controls(raw, ledger):
    state = AgentState.model_validate_json(raw)
    rid = state.reply_id
    cases = {}
    if len(state.get_awaiting_tool_calls()) == 3:
        for name, keys, direct, guarded in [
            ("batch-reverse", "BA", "BA", "BA"),
            ("batch-repeat", "BB", "BB", "B"),
            ("batch-conflict", "BB", "BB", "reject"),
            ("wrong-reply", "B", "B", "reject"),
            ("unknown-call", "B", "reject", "reject"),
            ("wrong-name", "B", "B", "reject"),
            ("tool-as-user", "Q", "Q", "reject"),
            ("wrong-question", "Q", "Q", "reject"),
        ]:
            event = receipt(rid, keys)
            block = event.execution_results[-1]
            if name == "batch-conflict":
                block.output = "different"
            if name == "wrong-reply":
                event.reply_id = "old-turn"
            if name == "wrong-question":
                block.metadata["answers"][0]["question"] = "另一个问题？"
            if name == "unknown-call":
                block.id = "missing"
            if name == "wrong-name":
                block.name = "Other"
            cases[name] = event, direct, guarded
    else:
        cases["replay-B"] = receipt(rid, "B"), "reject", "noop"
        cases["late-conflict"] = receipt(rid, "B"), "reject", "reject"
        cases["late-conflict"][0].execution_results[0].output = "different"
        cases["remaining-question"] = None, "reject", "park"

    out = []
    for name, (incoming, direct, guarded) in cases.items():
        source = "user-1" if name == "wrong-question" else "lookup-peer"
        sample = raw
        history = None
        if name == "wrong-reply":
            current = state.get_reply_message("expert")
            old = current.model_copy(deep=True, update={"id": "old-turn"})
            legacy = state.model_copy(update={"context": [old, *state.context]})
            sample, history = roundtrip(legacy)
        for path, expected in (("state", direct), ("ledger", guarded)):
            agent = build(AgentState.model_validate_json(sample))
            before = view(agent.state)
            log = []
            reason = None
            event = incoming.model_copy(deep=True) if incoming else None
            try:
                if path == "ledger":
                    validate(agent.state, ledger)
                    if event:
                        event = screen(agent.state, ledger, event, source)
                if path == "ledger" and event is None:
                    actual = "noop" if incoming else "park"
                else:
                    await stream(agent, event, log)
                    actual = "".join(b.id for b in results(agent.state.context))
            except ValueError as error:
                actual, reason = "reject", str(error)
            updated, check = roundtrip(agent.state)
            assert actual == expected, (path, name, expected, actual, reason)
            if actual in ("noop", "park", "reject"):
                assert json.loads(updated) == json.loads(sample) and not log
            elif name != "batch-conflict" and (path == "ledger" or name == "batch-reverse"):
                expect(agent.state, rid, expected)
            if history:
                assert agent.state.context[0] == old
            assert not agent.model.seen
            out.append(
                {
                    "case": name,
                    "path": path,
                    "source": source,
                    "history": history,
                    "input": incoming.model_dump(mode="json") if incoming else None,
                    "expected": expected,
                    "actual": actual,
                    "reason": reason,
                    "prior": before,
                    "events": events(log),
                    "roundtrip": check,
                }
            )
    for name, changed in [
        ("missing", None),
        ("old-format", dict(ledger, format=0)),
        ("foreign-version", dict(ledger, agentscope="0.0")),
        ("stale-reply", dict(ledger, reply_id="old")),
        ("lost-question", dict(ledger, pending=ledger["pending"][:-1])),
    ]:
        try:
            validate(state, changed)
        except ValueError as error:
            out.append(
                {
                    "case": name,
                    "path": "ledger",
                    "input": changed,
                    "expected": "reject",
                    "actual": "reject",
                    "reason": str(error),
                    "events": [],
                    "prior": view(state),
                }
            )
        else:
            raise AssertionError(name)
    return out


async def run(stage, path, folder, rid):
    log = []
    reads = {}
    ledger = None
    incoming = receipt(rid, stage) if stage in ("B", "A", "Q") else UserMsg(name="client", content="开始")
    prior = {"seed": "", "B": "", "A": "B", "Q": "BA", "initial": "", "leftover": "BA"}[stage]
    start = perf_counter_ns()
    if stage == "seed":
        agent = build(AgentState())
    else:
        origin = {"B": "seed", "A": path + "-B", "Q": path + "-A", "initial": "seed", "leftover": "ledger-A"}[
            stage
        ]
        raw = (folder / (origin + ".json")).read_bytes()
        reads["state"] = fingerprint(raw)
        state = AgentState.model_validate_json(raw)
        if path == "ledger":
            data = (folder / (origin + ".list")).read_bytes()
            reads["ledger"] = fingerprint(data)
            ledger = json.loads(data)
        if stage in ("initial", "leftover"):
            expect(state, rid, prior)
            return {"controls": await controls(raw, ledger), "reads": reads, "prior": view(state)}
        agent = build(state)
        if path == "ledger":
            incoming = screen(agent.state, ledger, incoming, "user-1" if stage == "Q" else "lookup-peer")
            assert incoming
    loaded = perf_counter_ns()
    await stream(agent, incoming, log)
    end = perf_counter_ns()
    state = agent.state
    if stage == "seed":
        rid = state.reply_id
        requested = [
            item(b) for _, e in log if isinstance(e, RequireExternalExecutionEvent) for b in e.tool_calls
        ]
        ledger = checklist(rid, requested)
        assert agent.model.seen == [[]]
    else:
        finished = [(t, e.tool_call_id) for t, e in log if isinstance(e, ToolResultEndEvent)]
        assert [k for _, k in finished] == [stage]
        if ledger is not None:
            ledger["pending"] = [it for it in ledger["pending"] if it["id"] != stage]
        assert agent.model.seen == ([[(k, ANSWERS[k]) for k in "BAQ"]] if stage == "Q" else [])
    done = prior + ("" if stage == "seed" else stage)
    expect(state, rid, done)
    if ledger is not None:
        validate(state, ledger)
    raw, check = roundtrip(state)
    prefix = "seed" if stage == "seed" else path + "-" + stage
    writes = {"state": save(folder / (prefix + ".json"), raw)}
    if ledger is not None:
        writes["ledger"] = save(folder / (prefix + ".list"), json.dumps(ledger, ensure_ascii=False).encode())
    return {
        "reply_id": rid,
        "received": incoming.model_dump(mode="json"),
        "prior": prior,
        "expected_done": done,
        "events": events(log),
        "model_inputs": agent.model.seen,
        "reads": reads,
        "writes": writes,
        "start_ns": start,
        "loaded_ns": loaded,
        "end_ns": end,
        "saved_ns": perf_counter_ns(),
        "roundtrip": check,
        "state": json.loads(raw),
        "ledger": ledger,
    }

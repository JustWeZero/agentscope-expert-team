"""Controlled gateway responses through the real offline AgentScope guest."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.checkpoints import State
from app.gateway import verified_state
from app.gateway.candidate import last_assistant, verified_turn, verify_feedback
from deploy.runner import guest

EXPERT = SimpleNamespace(name="reader")
QUESTION = "Check the reference."
TOOL = {
    "type": "function",
    "function": {
        "name": "read_slot",
        "description": "Read one public test slot",
        "parameters": {
            "type": "object",
            "properties": {"slot": {"type": "integer"}},
            "required": ["slot"],
        },
    },
}


def run_guest(monkeypatch, test, *tools):
    def serve(report, dispatch):
        assert report == {"agentscope": "2.0.13", "external_execution": 1}
        initial = {
            "op": "infer",
            "message": QUESTION,
            "name": EXPERT.name,
            "instructions": "Test only.",
        }
        if tools:
            initial["tools"] = list(tools)
        with pytest.raises(ValueError):
            dispatch({**initial, "tools": ["shell"]})
        assert dispatch(initial) == {"kind": "model", "message": QUESTION}
        test(dispatch)

    # Only bypass Linux cgroup metrics and the stdin/stdout framing.
    monkeypatch.setattr(guest, "usage", dict)
    monkeypatch.setattr(guest, "serve", serve)
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "1")
    guest.agent_session({})


def test_external_execution(monkeypatch):
    def roundtrip(dispatch):
        previous = None
        transcript = []

        def accept(candidate):
            state = verified_turn(
                candidate, EXPERT, uuid4(), QUESTION, transcript, 12, "source", previous
            )
            encoded = State.model_validate_json(state.model_dump_json())
            assert last_assistant(encoded) == transcript[-1]
            return encoded

        for i, (args, output) in enumerate(
            [('{"slot":"1"}', "Invalid slot type."), ('{"slot":1}', "Test result.")]
        ):
            call = {
                "type": "function",
                "id": f"call-{i}",
                "function": {"name": "read_slot", "arguments": args},
            }
            text = "Checking." if i == 0 else ""
            transcript.append(
                {"role": "assistant", "content": text or None, "tool_calls": [call]}
            )
            candidate = dispatch({"op": "complete", "text": text, "tool_calls": [call]})
            assert candidate["event"]["type"] == "REQUIRE_EXTERNAL_EXECUTION"
            for target in ("agent_state", "event", "both"):
                bad = deepcopy(candidate)
                if target != "agent_state":
                    bad["event"]["tool_calls"][0]["input"] = '{"slot": true}'
                if target != "event":
                    bad["agent_state"]["context"][1]["content"][-1]["input"] = (
                        '{"slot": true}'
                    )
                with pytest.raises(ValueError):
                    accept(bad)
            previous = accept(candidate)
            assert [p.id for p in previous.pending] == [call["id"]]
            previous.receipts[call["id"]] = output
            result = {"role": "tool", "tool_call_id": call["id"], "content": output}
            transcript.append(result)
            request = {
                "op": "feedback",
                "reply_id": previous.reply_id,
                "results": [result],
            }
            with pytest.raises(ValueError):
                dispatch({**request, "reply_id": "wrong"})
            with pytest.raises(ValueError):
                dispatch({**request, "results": [dict(result, tool_call_id="wrong")]})
            with pytest.raises(ValueError):
                dispatch({**request, "results": [result, result]})
            reply = dispatch(request)
            with pytest.raises(ValueError):
                dispatch(request)
            verify_feedback(reply, previous, transcript)
            bad = deepcopy(reply)
            bad["agent_state"]["context"][1]["content"][-1]["output"] = "changed"
            with pytest.raises(ValueError):
                verify_feedback(bad, previous, transcript)
            missing = previous.model_copy(update={"receipts": {}})
            with pytest.raises(ValueError):
                verify_feedback(reply, missing, transcript)

        transcript.append({"role": "assistant", "content": "Final."})
        end = dispatch({"op": "complete", "text": "Final.", "tool_calls": []})
        assert end["event"]["type"] == "REPLY_END"
        state = accept(end)
        assert not state.pending and not state.receipts
        assert state.results == {
            "call-0": "Invalid slot type.",
            "call-1": "Test result.",
        }
        assert state.reply_id == previous.reply_id
        state.context["transcript"][0]["content"] = "changed"
        with pytest.raises(ValueError):
            last_assistant(state)

    run_guest(monkeypatch, roundtrip, TOOL)


def test_plain_reply(monkeypatch):
    def answer(dispatch):
        reply = dispatch({"op": "complete", "text": "Final."})
        state = verified_state(reply, EXPERT, uuid4(), QUESTION, "Final.", 12)
        assert not state.pending and not state.results

    run_guest(monkeypatch, answer)


def test_declared_but_not_called(monkeypatch):
    def answer(dispatch):
        reply = dispatch({"op": "complete", "text": "Final.", "tool_calls": []})
        messages = [{"role": "assistant", "content": "Final."}]
        state = verified_turn(reply, EXPERT, uuid4(), QUESTION, messages, 12, None)
        assert last_assistant(state) == messages[-1]
        assert not state.pending and not state.results

    run_guest(monkeypatch, answer, TOOL)

"""Real AgentScope external execution with repeated names and disjoint IDs."""

from copy import deepcopy
from pathlib import Path
from runpy import run_path
from uuid import uuid4

import pytest

from app.checkpoints import State
from app.gateway.candidate import last_assistant, verified_turn, verify_feedback

helpers = run_path(str(Path(__file__).resolve().parents[2] / "P1-15/b/test_guest.py"))


def test_batch(monkeypatch):
    def test(dispatch):
        transcript = []
        previous = None

        def accept(reply):
            state = verified_turn(
                reply,
                helpers["EXPERT"],
                uuid4(),
                helpers["QUESTION"],
                transcript,
                7,
                "source",
                previous,
            )
            restored = State.model_validate_json(state.model_dump_json())
            assert last_assistant(restored) == transcript[-1]
            return restored

        for n in range(2):
            calls = [
                {
                    "type": "function",
                    "id": f"{n}-{letter}",
                    "function": {
                        "name": "read_slot",
                        "arguments": '{"slot":' + str(i) + "}",
                    },
                }
                for i, letter in enumerate("AB")
            ]
            turn = {"role": "assistant", "content": "Checking", "tool_calls": calls}
            transcript.append(turn)
            candidate = dispatch(
                {"op": "complete", "text": turn["content"], "tool_calls": calls}
            )
            altered = deepcopy(candidate)
            altered["event"]["tool_calls"].reverse()
            with pytest.raises(ValueError):
                accept(altered)
            previous = accept(candidate)
            assert [p.id for p in previous.pending] == [call["id"] for call in calls]
            previous.receipts = {
                p.id: "result " + p.id for p in reversed(previous.pending)
            }
            results = [
                {
                    "role": "tool",
                    "tool_call_id": p.id,
                    "content": previous.receipts[p.id],
                }
                for p in previous.pending
            ]
            request = {
                "op": "feedback",
                "reply_id": previous.reply_id,
                "results": results,
            }
            for bad in (results[::-1], results[:1], results[:1] * 2):
                with pytest.raises(ValueError):
                    dispatch({**request, "results": bad})
            reply = dispatch(request)
            transcript.extend(results)
            verify_feedback(reply, previous, transcript)
            with pytest.raises(ValueError):
                verify_feedback(reply, previous, transcript[:-2] + results[::-1])
        final = dispatch({"op": "complete", "text": "Done", "tool_calls": []})
        transcript.append({"role": "assistant", "content": "Done"})
        assert len(accept(final).results) == 4

    helpers["run_guest"](monkeypatch, test, helpers["TOOL"])

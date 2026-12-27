"""PI-01 on a real MCP read, summary and continuation across two lease epochs."""

import json
import secrets
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from performance import answer, chat, emit, lab, reported, request, totals
from scopes import once, queue

HISTORY = "前轮原始记录"
SUMMARY = "已核对前轮记录"


def turn(state, selection):
    user = state.user
    # Make one previous completed exchange eligible for compaction.
    with patch.object(lab.Handler, "chat", answer):
        receipt = chat.run(state, chat.command(user, selection, HISTORY))
    state.path = "conversations/" + receipt["conversation_id"]
    state.model.book.clear()
    state.model.tokenizations.clear()
    body = chat.command(
        user,
        selection | {"conversation_id": receipt["conversation_id"]},
        "查询指定记录并只返回最后一次的八位编号。",
    )
    key = once()
    current = request(user, "tasks", body, **key)
    holder = lab.dual.slot(state.admin)
    offer = queue.scan(state.db, holder)
    assert offer.message.root_id == current["root_id"]
    ticket = queue.claim(state.db, holder, offer, timedelta(seconds=14))
    assert ticket and queue.apply(state.db, holder, ticket, "start")
    return body, key, current, ticket


def model(state):
    send = lab.Handler.send

    def tokenize(self, value, **kwargs):
        if self.path == "/tokenize":
            messages = self.server.tokenizations[-1]["messages"]
            if any(m["role"] == "tool" for m in messages) and HISTORY in str(messages):
                value["count"] = self.server.context_limit - 32
        return send(self, value, **kwargs)

    def respond(self, generation, _text, _call, stream):
        assert self.authorized()
        body = self.server.book[-1]["body"]
        parts = body["messages"]
        n = len(self.server.book)
        call = None
        if n == 1:
            assert (
                HISTORY in str(parts)
                and body["tools"][0]["function"]["name"] == "lookup"
            )
            text = "正在查询。"
            call = {
                "name": "lookup",
                "arguments": '{"record_id":"fixture"}',
                "call_id": "call_" + uuid4().hex,
            }
            state.call = call["call_id"]
        elif n == 2:
            assert HISTORY in str(parts) and not body.get("tools")
            assert len(state.numbers) == 1
            text = SUMMARY
        else:
            assert n == 3 and HISTORY not in str(parts) and SUMMARY in str(parts)
            (tool,) = [m for m in parts if m["role"] == "tool"]
            assert tool["tool_call_id"] == state.call
            text = json.loads(tool["content"])["value"]["number"]
            assert text == state.numbers[0]
        lab.original_chat(self, generation, text, call, stream)

    return tokenize, respond


def exercise(state):
    selection = {
        "resource_id": str(state.expert.resource_id),
        "version": state.expert.version,
        "mode": "chat",
    }
    body, key, current, old = turn(state, selection)
    user = state.user
    root = current["root_id"]
    path = "usage?root_id=" + root
    state.seed = secrets.token_bytes(64)
    tokenize, respond = model(state)
    meter = iter(
        [
            totals(21, 3, cached=0, reasoning=0),
            totals(16, 4, cached=2, reasoning=1, estimated=True),
            totals(13, 6, cached=5, reasoning=2),
        ]
    )
    with (
        patch.object(lab.Handler, "send", tokenize),
        patch.object(lab.Handler, "chat", respond),
        reported(lambda: next(meter)),
    ):
        with pytest.raises(lab.Interrupted):
            lab.run(state, old, stop=True)
        assert len(state.numbers) == 1 and len(state.model.book) == 1
        assert request(user, path)["total"]["calls"] == 1
        winner = lab.compete(state, old)
        cp = lab.Checkpoints(state.db, winner.holder, winner, state.store)
        saved = cp.restore()
        assert saved.step == 2 and saved.files == {"work.bin": state.seed}
        assert not cp.save(2, saved.files, saved.state)
        lab.run(state, winner, restore=saved)

    view = request(user, "tasks/" + root)
    assert view["state"] == "done" and view["answer"] == state.numbers[0]
    report = request(user, path)
    (row,) = report["items"]
    assert row["attempt_no"] == 1 and row["root_id"] == root
    expected = {
        "calls": 3,
        "initial": 1,
        "summary": 1,
        "continuation": 1,
        "tool_continuation": 1,
        "guide_continuation": 0,
        "initial_tokens": 24,
        "summary_tokens": 20,
        "tool_continuation_tokens": 19,
        "retries": 0,
        "input_tokens": 50,
        "output_tokens": 13,
        "cached_tokens": 7,
        "reasoning_tokens": 3,
        "reported": 2,
        "estimated": 1,
        "unknown": 0,
        "reported_tokens": 43,
        "estimated_tokens": 20,
    }
    assert report["total"].items() <= row.items()
    assert expected.items() <= row.items(), report
    for _ in range(2):
        assert request(user, "tasks", body, **key) == current
        assert request(user, path) == report
        assert request(user, "tasks/" + root + "/events")["events"]
    ledger = state.admin.execute(
        """SELECT m.request_id::text,m.provider_request_id,m.purpose,m.lease_epoch,
                  m.request_id=o.final_request_id
           FROM model_call m JOIN task t USING(scope_id,task_id,attempt_no)
           JOIN expert_output o USING(scope_id,task_id,attempt_no)
           WHERE t.root_id=%s AND o.final_request_id IS NOT NULL ORDER BY m.request_no""",
        (int(root),),
    ).fetchall()
    assert len(ledger) == len({r[0] for r in ledger}) == len(state.model.book) == 3
    assert [r[:2] for r in ledger] == [
        (m["client"], m["provider"]) for m in state.model.book
    ]
    assert [r[2:] for r in ledger] == [
        ("initial", 1, False),
        ("summary", 2, False),
        ("continuation", 2, True),
    ]
    assert all(s not in str(report) for r in ledger for s in r[:2])
    assert len(state.numbers) == 1 and len(set(state.processes)) == 3
    emit(
        "PASS",
        epochs=[1, 2, 2],
        tool_reads=1,
        pairs=3,
        answer="continuation",
        duplicates=0,
        refreshes=2,
        extra_http=0,
        receipt_replays=2,
        **expected,
    )


if __name__ == "__main__":
    with lab.fixture() as state:
        exercise(state)

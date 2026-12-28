"""A released team produces a valid file-backed result and a separate failed step."""

import sys
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

TESTS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(TESTS / "P3-07"))
from scenario07 import drive, lab, release, request, rows, step, submit, write

from app.sandbox import Handle
from app.tools import work_files

NAME = "乙仓.txt"
TEXT = "乙仓盘点 7 箱"
EXTRA = "甲仓 5 箱"
MESSAGE = "甲仓 5 箱，乙仓 7 箱，共 12 箱。"


def setup(state):
    lab.dual.slot(state.admin)
    refs = []
    for key, tool in (("甲", "calculate"), ("乙", "file_read")):
        aid, _ = release(state, key + "仓专员", kind="native", tools=[{"name": tool}])
        refs.append({"origin": "personal", "id": aid, "version": 1})
    a, b = state.refs = refs
    steps = [
        {
            "key": "乙",
            "candidate": b,
            "output_fields": ["数量"],
            "required_files": [{"name": NAME, "must_contain": ["乙仓盘点", "7 箱"]}],
        },
        {
            "key": "甲",
            "candidate": a,
            "depends_on": ["乙"],
            "allowed_tools": [],
            "output_fields": ["数量"],
        },
    ]
    _, rid = release(
        state, "补件主管", kind="supervisor", candidates=refs, team={"steps": steps}
    )
    state.team = {"mode": "supervisor", "resource_id": rid, "version": 1}


def assign(state, root, key, epoch=1, **extra):
    candidate = state.refs[0 if key == "甲" else 1]
    action = dict(action="delegate", **step(key, candidate, **extra))
    return drive(state, root, action, "waiting", epoch=epoch)


def failed(state, *, text=TEXT, value=7):
    if not hasattr(state, "team"):
        setup(state)
    root, _ = submit(state, state.team)
    file = write(
        state.user,
        f"files/{root}",
        {"name": NAME, "mime": "text/plain", "text": text},
        201,
    )
    assign(state, root, "乙")
    pin = {
        "path": f"managed/{file['file_id']}/v1",
        "sha256": sha256(text.encode()).hexdigest(),
        "start": 1,
        "lines": 1,
    }
    dispatch = work_files.dispatch

    def with_handle(turn, scope, snapshot, pool, handle, action, args):
        value = Handle(
            owner=snapshot.owner,
            holder=turn.holder,
            epoch=str(turn.epoch),
            allocation=uuid4(),
        )
        return dispatch(
            turn, scope, snapshot, pool, value.model_dump(mode="json"), action, args
        )

    with patch.object(work_files, "dispatch", with_handle):
        drive(state, root, {"数量": value}, tools=[("file_read", pin)])
    assert text in str(state.model.book[-1]["messages"])
    assign(state, root, "甲", epoch=2)
    drive(
        state, root, "无效", "tool_denied", tools=[("calculate", {"expression": "1+2"})]
    )
    assert [s for _, s in rows(state, root)] == ["ready", "done", "failed"]
    return root


def finish(state, root):
    drive(state, root, {"action": "partial"}, epoch=3)
    assert request(state.user, f"tasks/{root}")["state"] == "partial"
    assert [s for _, s in rows(state, root)] == ["failed", "done", "failed"]
    return root


def partial(state):
    return finish(state, failed(state))


def complete(state, root, epoch=1):
    assign(state, root, "甲", epoch=epoch, inputs={"材料": EXTRA})
    assert [s for _, s in rows(state, root)] == ["waiting", "ready"]
    packet = str(state.model.book[0]["messages"])
    assert all(x in packet for x in ("inherited", TEXT, EXTRA))
    drive(state, root, {"数量": 5})
    assert EXTRA in str(state.model.book[0]["messages"])
    drive(state, root, MESSAGE, epoch=epoch + 1)
    assert [s for _, s in rows(state, root)] == ["done", "done"]
    assert request(state.user, f"tasks/{root}")["state"] == "done"

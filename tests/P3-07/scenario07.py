"""P3-07 fixtures use published definitions, delegated calls and the original wait keys."""

import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P3-06"))
from decisions import drive, emit, lab, members, request, rows, step, submit, write
from scopes import once

__all__ = [
    "ROOT",
    "ask",
    "delegate",
    "drive",
    "emit",
    "guide",
    "lab",
    "members",
    "once",
    "pair",
    "reply",
    "request",
    "rows",
    "setup",
    "step",
    "stop",
    "submit",
    "write",
]

FIELDS = (
    "root_id",
    "revision_no",
    "task_id",
    "attempt_no",
    "question_id",
    "wait_version",
)


def release(state, name, **settings):
    user = state.user
    spec = dict(
        name=name, model=state.model_ref, instructions="按分工核对库存。", **settings
    )
    aid = write(user, "agents", spec, 201)["id"]
    path = f"agents/{aid}"
    tag = user.get(path + "/draft").raise_for_status().headers["etag"]
    write(user, path + "/releases", {"name": name}, tag=tag)
    rid = request(user, path + "/releases")["releases"][0]["resource_id"]
    return aid, rid


def setup(state):
    lab.dual.slot(state.admin)
    state.refs = []
    for suffix in ("甲", "乙"):
        aid, rid = release(
            state,
            f"{suffix}仓专员",
            kind="native",
            tools=[{"name": "ask_user"}, {"name": "calculate"}],
        )
        state.refs.append({"origin": "personal", "id": aid, "version": 1})
    state.direct = {"mode": "mention", "resource_id": rid, "version": 1}
    _, rid = release(
        state, "双仓主管", kind="supervisor", candidates=state.refs, team={}
    )
    state.team = {"mode": "supervisor", "resource_id": rid, "version": 1}


def delegate(state, *proposals):
    root, _ = submit(state, state.team)
    drive(
        state,
        root,
        dict(action="delegate", **proposals[0], additional_steps=list(proposals[1:])),
        "waiting",
    )
    current = rows(state, root)
    assert len(current) == len(proposals) + 1, current
    return root


def ask(state, root, text):
    return drive(
        state, root, "等待", "waiting", tools=[("ask_user", {"question": text})]
    )


def pair(state):
    a, b = state.refs
    root = delegate(state, step("甲仓", a), step("乙仓", b))
    for name in ("甲", "乙"):
        ask(state, root, f"请确认{name}仓数量")
    snapshot = request(state.user, f"tasks/{root}")
    assert snapshot["state"] == "active"
    first, second = snapshot["questions"]
    assert first["expert"] != second["expert"]
    assert [q["task_id"] for q in (first, second)] == [
        str(t) for t, _ in rows(state, root)[1:]
    ]
    return root, first, second


def reply(question, text):
    return dict(command="reply", answer=text, **{k: question[k] for k in FIELDS})


def guide(question, epoch, text):
    return dict(
        command="guide",
        message=text,
        stop_epoch=epoch,
        **{k: question[k] for k in FIELDS},
    )


def stop(state, root, task, scope):
    path = f"tasks/{root}/graph"
    nodes = request(state.user, path)["nodes"]
    node = next(n for n in nodes if n["task_id"] == str(task))
    body = {k: node[k] for k in ("task_id", "attempt_no", "revision_no", "stop_epoch")}
    key = {"Idempotency-Key": uuid4().hex}
    result = write(state.user, path + "/stop", body | {"scope": scope}, key=key)
    assert write(state.user, path + "/stop", body | {"scope": scope}, key=key) == result
    return result["stopped"]

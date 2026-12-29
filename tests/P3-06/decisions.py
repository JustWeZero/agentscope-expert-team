"""Run a released supervisor and its children through the queue and HTTP model."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/e2e/p2"))
from authority import RUN, create, emit, lab, members, request, response, submit
from scopes import write

from app.identity import Rejected
from app.gateway import Turn
from app.team import batch


def supervisor(state, candidate, *, team=None, name="盘点主管"):
    user = state.user
    body = dict(
        kind="supervisor",
        name=name,
        model=state.model_ref,
        instructions="依照发布的分工核对仓库。",
        candidates=[candidate],
    )
    if team is not None:
        body["team"] = team
    aid = write(user, "agents", body, 201)["id"]
    path = f"agents/{aid}"
    tag = user.get(path + "/draft").raise_for_status().headers["etag"]
    write(user, path + "/releases", {"name": name}, tag=tag)
    target = request(user, path + "/releases")["releases"][0]
    return dict(mode="supervisor", resource_id=target["resource_id"], version=1)


def step(name, ref, **extra):
    return dict(key=name, candidate=ref, instruction="清点" + name, **extra)


def drive(state, root, answer, outcome="done", *, tools=(), resumed=False, epoch=None):
    state.model.book.clear()
    send = lab.original_chat

    def reply(handler, generation, text, call, stream):
        content = (
            json.dumps(answer, ensure_ascii=False)
            if isinstance(answer, dict)
            else answer
        )
        send(handler, generation, text if call else content, call, stream)

    with response(state, tools), patch.object(lab, "original_chat", reply):
        ticket = RUN(
            state.db,
            state.admin,
            state.gateway,
            state.store,
            root,
            outcome=outcome,
            recovered=resumed,
            expected_epoch=epoch,
        )
    return ticket.offer.message


def rows(state, root):
    return state.admin.execute(
        "SELECT task_id,state FROM task WHERE root_id=%s ORDER BY task_id", (int(root),)
    ).fetchall()


def exercise(state):
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    selection = supervisor(state, ref, team={"mode": "autonomous"})
    root, _ = submit(state, selection)
    drive(state, root, dict(action="delegate", **step("甲仓", ref)), "waiting")
    assert [s for _, s in rows(state, root)] == ["waiting", "ready"]
    read = Turn.read
    denied = []

    def try_redelegation(turn):
        result = read(turn)
        assert turn.delegated
        # The worker holds a real, current lease. Even a valid-shaped proposal
        # must be refused before consulting the candidate resolver.
        msg = turn.msg
        proposal = batch.Batch(
            action_id="redelegate", revision_no=msg.revision_no,
            attempt_no=msg.attempt_no, stop_epoch=msg.stop_epoch,
            **step("再次派工", ref),
        )
        try:
            with turn.authorized():
                batch.accept(turn.db, turn.key[0], int(root), turn.key[1], proposal, None)
        except Rejected as error:
            denied.append(error.code)
        return result

    with patch.object(Turn, "read", try_redelegation):
        drive(state, root, "甲仓有七件")
    assert denied == ["delegate_denied"]
    emit("worker_redelegation", denied=denied, tasks=len(rows(state, root)))
    assert [s for _, s in rows(state, root)] == ["ready", "done"]
    drive(state, root, "七件", resumed=True)
    assert "甲仓有七件" in str(state.model.book)
    assert [s for _, s in rows(state, root)] == ["done", "done"]
    db = state.admin
    assert db.execute(
        "SELECT count(*) FROM team_interval a JOIN team_interval b USING(scope_id,task_id) WHERE a.phase=b.phase AND a.phase='active' AND a.interval_id<b.interval_id AND a.ended_at>b.began_at"
    ).fetchone() == (0,)
    assert db.execute(
        "SELECT count(*) FROM supervisor_decision WHERE action='deliver'"
    ).fetchone() == (1,)
    emit("delegation", overlapping_decisions=0, finals=1, status="PASS")


if __name__ == "__main__":
    with members() as state:
        exercise(state)

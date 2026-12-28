"""X07 and X31 through a real supervisor, two child leases and authenticated MCP."""

import secrets
from dataclasses import replace
from unittest.mock import patch

import pytest
from decisions import (
    drive,
    emit,
    lab,
    members,
    request,
    rows,
    step,
    submit,
    supervisor,
    write,
)
from peer import MODEL

from app.gateway import variables


def exercise(state):
    lab.dual.slot(state.admin)
    user = state.user
    personal = next(
        w for w in request(user, "auth/me")["workspaces"] if w["kind"] == "personal"
    )
    request(user, "auth/workspace", {"workspace_id": personal["workspace_id"]})
    state.model.model = MODEL
    options = request(user, "agents")["options"]
    (state.model_ref,) = (
        m["ref"] for m in options["models"] if m["ref"]["origin"] == "personal"
    )
    (tool,) = (t["ref"] for t in options["tools"] if t["ref"]["name"] == "lookup")
    other = secrets.token_hex(24)
    request(
        user,
        "settings/variables",
        {
            "name": "OTHER_SERVICE",
            "scope": "personal",
            "value": other,
            "grants": [{"workspace_id": personal["workspace_id"], "host": "127.0.0.1"}],
        },
        201,
    )
    doc = {
        "kind": "native",
        "name": "编号查询",
        "instructions": "查询编号。",
        "model": state.model_ref,
        "tools": [tool],
    }
    aid = write(user, "agents", doc, 201)["id"]
    path = f"agents/{aid}"
    tag = user.get(path + "/draft").raise_for_status().headers["etag"]
    write(user, path + "/releases", {"name": "查询"}, tag=tag)
    ref = {"origin": "personal", "id": aid, "version": 1}
    team = {
        "steps": [
            {"key": "离线", "candidate": ref, "required": False, "allowed_tools": []},
            {"key": "查询", "candidate": ref, "allowed_tools": ["lookup"]},
        ]
    }
    selection = supervisor(state, ref, team=team)
    root, _ = submit(state, selection | {"read_only": True})
    operation = ("lookup", {"record_id": "fixture"})
    db = state.admin
    parent = drive(state, root, dict(action="delegate", **step("离线", ref)), "waiting")
    assert [s for _, s in rows(state, root)] == ["waiting", "ready"]
    denied = drive(state, root, "不应发送", "tool_denied", tools=[operation])
    assert not state.model.book[0].get("tools")
    assert [s for _, s in rows(state, root)] == ["ready", "failed"]
    assert not state.numbers
    assert db.execute("SELECT count(*) FROM runtime_variable_reference").fetchone() == (
        0,
    )
    assert db.execute("SELECT count(*) FROM capability_dispatch").fetchone() == (0,)
    emit("delegated_denied", calls=0, variables=0, tools=[])
    resumed = drive(
        state,
        root,
        dict(action="delegate", **step("查询", ref)),
        "waiting",
        resumed=True,
    )
    assert resumed.task_id == parent.task_id and "failed" in str(state.model.book)
    assert [s for _, s in rows(state, root)] == ["waiting", "failed", "ready"]
    original = variables.placeholder
    probes = []

    def probe(turn, invocation, name):
        unbound = replace(invocation, remote=None)
        with pytest.raises(variables.VariableDenied):
            original(turn, unbound, name)
        with pytest.raises(variables.VariableDenied):
            original(turn, invocation, "OTHER_SERVICE")
        reference = original(turn, invocation, name)
        with pytest.raises(variables.VariableDenied):
            variables.redeem(turn, unbound, reference)
        with pytest.raises(variables.VariableDenied):
            variables.redeem(turn, replace(invocation, call_id="other"), reference)
        probes.append(turn.key[1])
        return reference

    with patch.object(variables, "placeholder", probe):
        child = drive(state, root, "已查询编号", tools=[operation])
    assert len({parent.task_id, denied.task_id, child.task_id}) == 3
    assert probes == [int(child.task_id)]
    assert [t["function"]["name"] for t in state.model.book[0]["tools"]] == ["lookup"]
    assert len(state.numbers) == 1
    assert state.numbers[0] in state.model.book[-1]["messages"][-1]["content"]
    forbidden = (other, state.sentinel, state.model.secret, "aet-var:")
    assert all(value not in str(state.model.book) for value in forbidden)
    assert [s for _, s in rows(state, root)] == ["ready", "failed", "done"]
    completed = drive(state, root, "核对完成", epoch=3)
    assert completed.task_id == parent.task_id and "已查询编号" in str(state.model.book)
    assert [s for _, s in rows(state, root)] == ["done", "failed", "done"]
    assert db.execute(
        "SELECT count(*) FROM question WHERE root_id=%s", (int(root),)
    ).fetchone() == (0,)
    assert all(value not in str(state.model.book) for value in forbidden)
    assert len(state.numbers) == 1
    assert db.execute(
        """SELECT r.task_id, r.name, r.redemptions, d.result IS NOT NULL
           FROM runtime_variable_reference r
           FULL JOIN capability_dispatch d USING(scope_id,task_id,call_id)"""
    ).fetchall() == [(int(child.task_id), "MCP_TOKEN", 2, True)]
    assert db.execute(
        """SELECT child_id, state FROM supervisor_receipt
           WHERE task_id=%s ORDER BY receipt_no""",
        (int(parent.task_id),),
    ).fetchall() == [(int(denied.task_id), "failed"), (int(child.task_id), "done")]
    actions = [
        a
        for (a,) in db.execute(
            "SELECT action FROM supervisor_decision WHERE task_id=%s ORDER BY decision_no",
            (int(parent.task_id),),
        )
    ]
    assert actions == ["delegate", "delegate", "deliver"]
    emit(
        "delegated_allowed",
        calls=len(state.numbers),
        child_variables=1,
        redemptions=2,
        foreign_denied=4,
        pending=0,
    )
    emit("supervisor", decisions=actions, receipts=["failed", "done"], state="done")
    emit("PASS")


if __name__ == "__main__":
    with members() as state:
        exercise(state)

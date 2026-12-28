"""Exercise the issued child contract in actual scheduler and runner transactions."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from limits import create, emit, members, meter, remember, request, run, submit

from app.gateway import variables
from app.gateway.policy import effective
from app.identity import Rejected
from app.storage import Scope, scoped
from app.team.permissions import freeze
from app.team.policy import authorize
from contracts.agents import AgentContent, AgentOptions, TeamPolicy, TeamStep
from contracts.models import Blocked


def issue(state, selection, *, parent=None):
    """The fixture issues a target but grants no capabilities until freeze."""
    from leases import sibling

    db = state.admin
    if parent is None:
        root, _ = submit(state, selection)
        sid, source = db.execute(
            """UPDATE task SET ready_at=clock_timestamp()+interval '1 hour'
               WHERE root_id=%s RETURNING scope_id,task_id""",
            (int(root),),
        ).fetchone()
    else:
        sid, root, source = parent.scope_id, parent.root_id, parent.task_id
    root = int(root)
    with db.transaction():
        sibling(state, root, selection)
        child = db.execute(
            "SELECT max(task_id) FROM task WHERE root_id=%s", (root,)
        ).fetchone()[0]
        db.execute(
            """INSERT INTO task_edge(scope_id,root_id,revision_no,source_id,target_id,kind)
               VALUES (%s,%s,1,%s,%s,'delegate')""",
            (sid, root, source, child),
        )
        instance = db.execute(
            """INSERT INTO chat_instance(scope_id,conversation_id,resource_id,version)
               SELECT scope_id,conversation_id,%s,%s FROM root_task
               WHERE (scope_id,root_id)=(%s,%s) RETURNING instance_id""",
            (int(selection["resource_id"]), selection["version"], sid, root),
        ).fetchone()[0]
        db.execute("INSERT INTO task_instance VALUES(%s,%s,%s)", (sid, child, instance))
    return SimpleNamespace(
        issuer=SimpleNamespace(scope_id=sid, root_id=root, task_id=source),
        scope_id=sid,
        task_id=child,
        root_id=root,
        revision_no=1,
        attempt_no=1,
        resource_id=int(selection["resource_id"]),
        version=selection["version"],
    )


def identity(state, child):
    return Scope(
        *state.admin.execute(
            """SELECT scope_id,org_id,workspace_id,principal_id
           FROM membership WHERE scope_id=%s""",
            (child.scope_id,),
        ).fetchone()
    )


def approve(state, child, candidate, **limits):
    with scoped(state.db, identity(state, child)) as db:
        args = db, child.scope_id, child.task_id
        step = TeamStep(key="核对", candidate=candidate, **limits)
        if candidate["origin"] == "personal":
            options = AgentOptions.model_validate(
                request(state.user, "agents")["options"]
            )
            doc = AgentContent(
                name="团队",
                candidates=[step.candidate],
                team=TeamPolicy(steps=[step], common_conditions=["批号"]),
            )
            with pytest.raises(Rejected) as missing:
                authorize(doc, options, step.key, step.candidate, set(), {})
            assert missing.value.code == "input_missing"
            step = authorize(doc, options, step.key, step.candidate, set(), {"批号": 7})
        with pytest.raises(Blocked):
            effective(db, child)
        with pytest.raises(Rejected):
            altered = step.candidate.model_copy(update={"version": child.version + 1})
            freeze(*args, step.model_copy(update={"candidate": altered}))
        with pytest.raises(Rejected):
            freeze(*args, step.model_copy(update={"allowed_tools": ["unknown"]}))
        freeze(*args, step, instruction="只核对编号")
        freeze(*args, step, instruction="只核对编号")
        with pytest.raises(Rejected) as conflict:
            freeze(*args, step, instruction="更改指令")
        assert conflict.value.status == 409
        return effective(db, child)


def native(state):
    create(state)
    candidate = {"origin": "personal", "id": state.aid, "version": 1}
    for n, (readonly, step_only, names) in enumerate(
        [
            (True, False, None),
            (False, True, None),
            (False, False, ["calculate"]),
            (False, False, ["remember"]),
        ]
    ):
        child = issue(state, state.selection | {"read_only": readonly})
        policy = approve(
            state, child, candidate, read_only=step_only, allowed_tools=names
        )
        assert policy.delegated and policy.read_only == (readonly or step_only)
        if n == 3:
            inherited_step(state, child, candidate)
        expected = "done" if n == 3 else "tool_denied"
        tools = run(state, str(child.root_id), [remember("child")], expected)
        assert state.model.book[0]["messages"][-1]["content"] == "只核对编号"
        assert tools == (["remember"] if n == 3 else ["calculate"])
        assert meter(state) == ([("native_memory", 1)] if n == 3 else [])
        emit(
            "delegated",
            goal=readonly,
            step=step_only,
            ceiling=names,
            tools=tools,
            writes=int(n == 3),
        )


def postpone(state, task):
    state.admin.execute(
        "UPDATE task SET ready_at=clock_timestamp()+interval '1 hour' WHERE task_id=%s",
        (task.task_id,),
    )


def inherited_step(state, child, candidate):
    grandchild = issue(state, state.selection, parent=child)
    postpone(state, grandchild)
    with scoped(state.db, identity(state, grandchild)) as db:
        step = TeamStep(key="复查", candidate=candidate, allowed_tools=["calculate"])
        with pytest.raises(Rejected):
            freeze(db, grandchild.scope_id, grandchild.task_id, step)
    inherited = approve(state, grandchild, candidate)
    assert inherited.allowed_tools == {"remember"}
    emit("inherited", expansion=False, ceiling=sorted(inherited.allowed_tools))


def submission_barrier(state):
    candidate = {"origin": "personal", "id": state.aid, "version": 1}
    for phase, tools in (
        ("waiting", None),
        ("ready", ["calculate", "remember"]),
        ("blocked", ["remember"]),
    ):
        first = issue(state, state.selection)
        approve(state, first, candidate, read_only=True)
        child = issue(state, state.selection, parent=first.issuer)
        approve(state, child, candidate, allowed_tools=tools)
        edge = first.scope_id, first.task_id, child.task_id
        with state.admin.transaction():
            state.admin.execute(
                """INSERT INTO task_edge(scope_id,source_id,target_id,root_id,revision_no,kind)
                   VALUES (%s,%s,%s,%s,1,'depends')""",
                (*edge, first.root_id),
            )
            state.admin.execute(
                """INSERT INTO task_barrier(scope_id,source_id,target_id,source_attempt,target_attempt,phase)
                   VALUES (%s,%s,%s,1,1,'submit_after')""",
                edge,
            )
        with scoped(state.db, identity(state, child)) as db:
            preparing = effective(db, child)
            assert preparing.permits("calculate", native=True) == (phase != "blocked")
            assert not preparing.permits("remember", native=True)
            assert not preparing.permits("calculate")
            remote = SimpleNamespace(name="calculate")
            assert preparing.discovery([remote], ["rule"]) == ((), ())
        before = meter(state)
        root = str(first.root_id)
        if phase == "waiting":
            postpone(state, first)
            declared = run(state, root, [remember("premature")], "tool_denied")
            assert declared == ["calculate"]
            assert meter(state) == before
            emit("submit_after_waiting", tools=declared, writes=0, remote_visible=False)
        elif phase == "ready":
            assert run(state, root, []) == ["calculate"]
            assert meter(state) == before
            assert run(state, root, [remember("released")]) == tools
            writes = dict(meter(state))["native_memory"] - dict(before).get("native_memory", 0)
            assert writes == 1
            emit("submit_after_ready", tools=tools, writes=writes)
        else:
            postpone(state, child)
            declared = run(state, root, [remember("forbidden")], "tool_denied")
            assert declared == ["calculate"]
            with scoped(state.db, identity(state, child)) as db:
                with pytest.raises(Blocked) as denied:
                    effective(db, child)
            assert denied.value.code == "forbidden"
            assert meter(state) == before
            emit("submit_after_blocked", reason=denied.value.code, writes=0)


def remote(state):
    from peer import MODEL

    state.model.model = MODEL
    space = next(
        w
        for w in request(state.user, "auth/me")["workspaces"]
        if w["kind"] == "personal"
    )
    request(state.user, "auth/workspace", {"workspace_id": space["workspace_id"]})
    target = {
        "mode": "chat",
        "resource_id": str(state.expert.resource_id),
        "version": state.expert.version,
        "read_only": True,
    }
    candidate = {
        "origin": "preset",
        "id": target["resource_id"],
        "version": target["version"],
    }
    operation = ("lookup", {"record_id": "fixture"})
    child = issue(state, target)
    denied = approve(state, child, candidate, allowed_tools=[])
    assert not denied.permits("lookup")
    assert state.admin.execute(
        "SELECT count(*) FROM runtime_variable_reference"
    ).fetchone() == (0,)
    assert not run(state, str(child.root_id), [operation], "tool_denied")
    assert not state.numbers
    assert state.admin.execute(
        "SELECT count(*) FROM runtime_variable_reference"
    ).fetchone() == (0,)
    emit("child_denied", remote_calls=0, redemptions=0)
    child = issue(state, target)
    policy = approve(state, child, candidate, allowed_tools=["lookup"])
    assert policy.permits("lookup")
    attempts = []
    original = variables.placeholder

    def probe(turn, invocation, name):
        other = variables.Invocation(
            invocation.reply_id, invocation.call_id, invocation.host
        )
        with pytest.raises(variables.VariableDenied):
            original(turn, other, name)
        with pytest.raises(variables.VariableDenied):
            original(turn, invocation, "UNKNOWN")
        ref = original(turn, invocation, name)
        with pytest.raises(variables.VariableDenied):
            variables.redeem(turn, other, ref)
        attempts.append(True)
        return ref

    with patch.object(variables, "placeholder", probe):
        assert run(state, str(child.root_id), [operation]) == ["lookup"]
    assert attempts == [True] and len(state.numbers) == 1
    assert state.numbers[0] in state.model.book[-1]["messages"][-1]["content"]
    refs = state.admin.execute(
        """SELECT task_id,name,redemptions FROM runtime_variable_reference"""
    ).fetchall()
    assert refs == [(child.task_id, "MCP_TOKEN", 2)]
    emit("child_allowed", remote_calls=1, redemptions=2, foreign_denied=3)


if __name__ == "__main__":
    with members() as state:
        native(state)
        submission_barrier(state)
        remote(state)
        emit("PASS")

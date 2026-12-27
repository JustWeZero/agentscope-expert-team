"""X14-01 controlled write counter and PI-04 signed member access."""

import json
import runpy
import sys
from pathlib import Path
from statistics import median
from time import perf_counter, sleep
from unittest.mock import patch
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P2-14/server")]
from scopes import emit, lab, members, once, request, write

RUN = runpy.run_path(str(ROOT / "tests/P2-04/server/trials.py"))["execution"]
MESSAGE = "按当前权限记录核对标记。"


def create(state):
    user = state.user
    lab.dual.slot(state.admin)
    actor = request(user, "auth/me")
    assert actor["workspace_id"] not in actor["managed_workspace_ids"]
    settings = {
        "kind": "native",
        "name": "逐笔授权",
        "model": state.model_ref,
        "instructions": "严格按本次授权范围执行。",
        "tools": [{"name": name} for name in ("calculate", "remember", "ask_user")],
    }
    aid = write(user, "agents", settings, 201)["id"]
    path = f"agents/{aid}"
    review = user.get(path + "/draft").raise_for_status()
    tag = review.headers["etag"]
    request(user, path + "/preview", {}, **{"If-Match": tag})
    assert not state.model.book
    write(user, path + "/releases", {"name": "发布版"}, tag=tag)
    rid = request(user, path + "/releases")["releases"][0]["resource_id"]
    state.selection = {"mode": "mention", "resource_id": rid, "version": 1}
    state.aid = aid
    state.actor = actor
    state.admin.execute("""
        CREATE TABLE write_meter(origin text,scope_id bigint,edition int);
        CREATE FUNCTION meter() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
          SET search_path=pg_catalog AS $$
        BEGIN
           INSERT INTO public.write_meter VALUES(TG_TABLE_NAME,NEW.scope_id,NEW.version);
           RETURN NULL;
        END $$;
        CREATE TRIGGER meter AFTER INSERT OR UPDATE ON public.native_memory
          FOR EACH ROW EXECUTE FUNCTION meter();
        CREATE TRIGGER meter AFTER INSERT OR UPDATE ON public.agent_trial_memory
          FOR EACH ROW EXECUTE FUNCTION meter();
    """)
    emit("preview", native=True, model_posts=0, writes=0)


def meter(state):
    return state.admin.execute(
        "SELECT origin,count(*) FROM write_meter GROUP BY 1 ORDER BY 1"
    ).fetchall()


def response(state, actions):
    def reply(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.authorized()
        self.send_response(200)
        if self.path == "/tokenize":
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.send({"count": 384, "max_model_len": 8192}, document=True)
            return
        self.server.book.append(body)
        idx = len(self.server.book) - 1
        call = None
        if idx < len(actions):
            name, params = actions[idx]
            call = {
                "name": name,
                "arguments": json.dumps(params),
                "call_id": "inv_" + uuid4().hex,
            }
        self.send_header("X-Request-ID", uuid4().hex)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        lab.original_chat(self, "gen_" + uuid4().hex, "已处理。", call, body["stream"])

    return patch.object(lab.Handler, "reply", reply)


def run(state, root, actions, outcome="done"):
    state.model.book.clear()
    with response(state, actions):
        RUN(state.db, state.admin, state.gateway, state.store, root, outcome=outcome)
    assert not any(state.model.secret in str(body) for body in state.model.book)
    assert state.admin.execute(
        "SELECT count(*) FROM question WHERE root_id=%s", (int(root),)
    ).fetchone() == (0,)
    return [t["function"]["name"] for t in state.model.book[0].get("tools", [])]


def plan(state, mode):
    return request(
        state.user,
        "trials/plan",
        {
            "agent_id": state.aid,
            "revision": 2,
            "mode": mode,
            "message": MESSAGE,
        },
        201,
    )


def start(state, p, status=201):
    return request(
        state.user,
        "trials",
        {"plan_id": p["plan_id"], "message": MESSAGE},
        status,
        **once(),
    )


def remember(label):
    return "remember", {"key": label, "expected_version": 0, "value": "ok"}


def expired_question(state):
    state.model.book.clear()
    proposal = plan(state, "live")
    expiring, deadline = state.admin.execute(
        """INSERT INTO agent_trial_plan(scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,expires_at)
           SELECT scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,clock_timestamp()+interval '4 seconds'
             FROM agent_trial_plan WHERE plan_id=%s RETURNING plan_id,expires_at""",
        (UUID(proposal["plan_id"]),),
    ).fetchone()
    root = start(state, {"plan_id": str(expiring)})["root_id"]
    while state.admin.execute("SELECT clock_timestamp()<%s", (deadline,)).fetchone()[0]:
        sleep(0.05)
    with response(state, [("ask_user", {"question": "已过期的询问"})]):
        try:
            RUN(
                state.db,
                state.admin,
                state.gateway,
                state.store,
                root,
                outcome="tool_denied",
            )
        finally:
            opened = state.admin.execute(
                "SELECT count(*) FROM question WHERE root_id=%s", (int(root),)
            ).fetchone()[0]
            emit("expired_question", open=opened)
            assert opened == 0


def submit(state, selection):
    user = state.user
    p = request(user, "chat/preview", selection)
    body = {
        **selection,
        "command": "submit",
        "message": MESSAGE,
        "fingerprint": p["fingerprint"],
    }
    k = once()
    receipt = request(user, "tasks", body, **k)
    assert request(user, "tasks", body, **k) == receipt
    return receipt["root_id"], p


def benchmark(state):
    before = len(state.model.book)
    samples = {"review": [], "submit": [], "run": []}
    for n in range(5):
        start = perf_counter()
        review = request(state.user, "chat/preview", state.selection)
        samples["review"].append(round((perf_counter() - start) * 1000, 2))
        body = {
            **state.selection,
            "command": "submit",
            "message": MESSAGE,
            "fingerprint": review["fingerprint"],
        }
        start = perf_counter()
        root = request(state.user, "tasks", body, **once())["root_id"]
        samples["submit"].append(round((perf_counter() - start) * 1000, 2))
        start = perf_counter()
        assert "remember" in run(state, root, [remember(f"test-{n}")])
        samples["run"].append(round((perf_counter() - start) * 1000, 2))
        assert len(state.model.book) == 2
    assert not before and meter(state) == [("native_memory", 5)]
    emit(
        "timings",
        ms=samples,
        median_ms={key: median(values) for key, values in samples.items()},
        runs=5,
        writes=5,
        duplicates=0,
    )


def exercise(state):
    sim = plan(state, "simulate")
    live = plan(state, "live")
    assert (
        not sim["permissions"]["writable_objects"]
        and live["permissions"]["writable_objects"]
    )
    assert set(live["external_fields"]) >= {
        "message",
        "instructions",
        "permitted_tool_definitions",
        "tool_results",
    }
    assert not state.model.book and not meter(state)
    root = start(state, sim)["root_id"]
    assert run(state, root, [remember("blocked")], "tool_denied") == ["calculate"]
    assert not meter(state)
    expired = state.admin.execute(
        """INSERT INTO agent_trial_plan(scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,expires_at)
           SELECT scope_id,agent_id,draft_revision,mode,input_hash,approval_hash,clock_timestamp()-interval '1 second'
           FROM agent_trial_plan WHERE plan_id=%s RETURNING plan_id""",
        (UUID(live["plan_id"]),),
    ).fetchone()[0]
    assert (
        start(state, {"plan_id": str(expired)}, 409)["error"]["code"] == "plan_expired"
    )
    assert not meter(state)
    root = start(state, live)["root_id"]
    assert "remember" in run(state, root, [remember("allowed")])
    assert meter(state) == [("agent_trial_memory", 1)]
    assert request(state.user, "usage")["total"]["calls"] == 0
    assert request(state.user, "usage?account=trial")["total"]["calls"] == 3
    emit(
        "trial",
        simulate_writes=0,
        expired_writes=0,
        live_writes=1,
        trial_calls=3,
        formal_calls=0,
    )
    root, review = submit(state, state.selection)
    assert set(review["external_fields"]) == set(live["external_fields"]) - {
        "trial_history"
    }
    wrong = remember("correctable")
    bad = [
        ("remember", wrong[1] | {"expected_version": "bad"}),
        ("remember", wrong[1] | {"principal_id": "999"}),
    ]
    assert "remember" in run(state, root, [*bad, wrong])
    assert meter(state) == [("agent_trial_memory", 1), ("native_memory", 1)]
    assert len(state.model.book) == 4
    assert all(
        set(body["messages"][0]) >= {"role", "content"}
        and body["messages"][0]["role"] == "system"
        for body in state.model.book
    )
    assert state.model.book[0]["messages"][-1] == {"role": "user", "content": MESSAGE}
    assert [item["function"]["name"] for item in state.model.book[0]["tools"]] == [
        "ask_user",
        "calculate",
        "remember",
    ]
    for body in state.model.book[1:3]:
        result = body["messages"][-1]
        call = body["messages"][-2]["tool_calls"][0]
        assert (
            result["tool_call_id"] == call["id"]
            and "invalid_arguments" in result["content"]
        )
    assert (
        review["writable"]
        and review["permissions"]["external_targets"]
        == live["permissions"]["external_targets"]
    )
    assert request(state.user, "usage")["total"]["calls"] == 4
    assert request(state.user, "usage?account=trial")["total"]["calls"] == 3
    emit(
        "direct",
        invalid=2,
        writes=1,
        trial_calls=3,
        formal_calls=4,
        declared_fields=review.get("external_fields"),
    )
    root, _ = submit(state, state.selection)
    from app.runner import tools

    actual = tools.invoke_native

    def revoke(turn, *args, **kwargs):
        changed = state.admin.execute(
            """UPDATE native_binding SET revoked_at=clock_timestamp()
               WHERE (scope_id,resource_id,version,name)=(%s,%s,%s,'remember')""",
            (turn.key[0], int(turn.msg.resource_id), turn.msg.version),
        )
        assert changed.rowcount == 1
        return actual(turn, *args, **kwargs)

    with patch.object(lab.runner, "invoke_native", revoke):
        assert "remember" in run(
            state, root, [remember("stale")], "authorization_changed"
        )
    assert meter(state) == [("agent_trial_memory", 1), ("native_memory", 1)]
    emit("revoked", declared=True, downstream=0)


if __name__ == "__main__":
    with members() as state:
        create(state)
        if "--expiry" in sys.argv:
            expired_question(state)
        elif "--performance" in sys.argv:
            benchmark(state)
        else:
            exercise(state)
            expired_question(state)
        emit("PASS")

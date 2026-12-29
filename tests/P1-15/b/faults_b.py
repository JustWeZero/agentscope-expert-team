"""Controlled failures in the real sandbox, not evidence of live model behavior."""

from contextlib import ExitStack
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
from onsite_b import TOOL, Handler, Probe, emit, lab, login, question, reply, runner
from playwright.sync_api import expect, sync_playwright

from app.catalog.presets import publish
from app.storage import Scope


def run():
    tools = [(TOOL, {"short": "12345678", "details": "12345678 " + "x" * 830})]
    with (
        ExitStack() as stack,
        lab(
            "controlled",
            tools=tools,
            lease=10,
        ) as (admin, db, pool, gateway, store, expert, server, base, accounts, _),
        httpx.Client(
            base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
        ) as api,
        pool,
    ):
        api.post("auth/login", json=accounts["owner"]).raise_for_status()
        stack.enter_context(patch.object(Handler, "reply", reply))
        probe = Probe(admin, store)
        probe.attach(stack, gateway)

        def browser_check(case, root):
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(viewport={"width": 390, "height": 844})
                home = base.split("api/v1")[0]
                login(page, home, accounts["owner"])
                if page.get_by_test_id("space-public").is_visible():
                    page.get_by_test_id("space-public").click()
                    expect(page.get_by_test_id("pending-count")).to_be_visible()
                page.goto(home + "?task=" + root + "&view=task")
                page.set_default_timeout(15000)
                if case == "correct":
                    test = page.get_by_test_id
                    expect(test("tool-progress")).to_have_count(4, timeout=15000)
                    expect(test("tool-result")).to_have_count(2)
                    expect(test("tool-result").first).to_contain_text("参数无效")
                    expect(test("tool-result").last).to_have_text("12345678")
                    test("tool-toggle").click()
                    expect(test("tool-result").first).to_be_hidden()
                    expect(test("answer")).to_be_visible()
                    page.reload()
                    expect(test("tool-result")).to_have_count(2)
                    assert page.evaluate(
                        "document.documentElement.scrollWidth<=innerWidth"
                    )
                    emit("multi_trace", calls=2, values=2, real_queries=1, width=390)
                    return
                if case == "unknown":
                    expect(page.get_by_test_id("waiting")).to_contain_text(
                        "不会自动重发"
                    )
                    expect(page.get_by_test_id("cancel")).to_be_enabled()
                else:
                    expect(page.get_by_role("alert")).to_contain_text("工具请求已拒绝")
                expect(page.get_by_test_id("answer")).to_have_count(0)
                assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
                browser.close()
                emit("browser", scenario=case, width=390, answer=False)

        original = pool.call
        invoke = runner.invoke

        def command(path, body):
            return (
                api.post(path, headers={"Idempotency-Key": uuid4().hex}, json=body)
                .raise_for_status()
                .json()
            )

        def next_dispatch():
            # A nonblocking scan can miss a just-committed dispatch. Never rerun
            # a claimed task, even when its execution outcome is unknown.
            deadline = monotonic() + 5
            while True:
                result = runner.run_once(pool, db, gateway, store)
                if result is not None:
                    return result
                assert monotonic() < deadline, "dispatch unavailable"
                sleep(0.05)

        def trial(case, outcome, queries=0, posts=1, conversation=None):
            server.scenario = probe.scenario = case
            body = {
                "command": "submit",
                "resource_id": str(expert.resource_id),
                "version": expert.version,
                "message": question("details" if conversation else "short"),
                "conversation_id": conversation,
            }
            if case == "history":
                body["message"] = "填充" + "x" * 665
            path = "tasks/" + command("tasks", body)["root_id"]
            start = len(server.book)
            reads = len(probe.queries)
            feedbacks = len(probe.feedback)

            def intercept(op, **kw):
                result = original(op, **kw)
                if op == "complete" and case == "tamper":
                    result["event"]["tool_calls"][0]["input"] = (
                        '{"object_id":"private","field":"short"}'
                    )
                if op == "feedback" and case == "feedback":
                    result["consumed"] = ["other"]
                return result

            if case == "loop":
                server.loop_start = start

            def dispatch(*args):
                if case == "revoke":
                    admin.execute("UPDATE preset_tool SET revoked_at=clock_timestamp()")
                elif case == "cancel":
                    snap = api.get(path).raise_for_status().json()
                    command(path + "/cancel", snap["allowed_actions"][0])
                elif case == "expired":
                    turn = args[0]
                    deadline = monotonic() + 40
                    while True:
                        remaining, epoch = admin.execute(
                            """SELECT extract(epoch FROM due-clock_timestamp()),lease_epoch
                               FROM task WHERE task_id=%s""",
                            (turn.key[1],),
                        ).fetchone()
                        assert epoch == turn.epoch == 1 and remaining is not None
                        if remaining <= 0:
                            break
                        assert monotonic() < deadline, "lease did not expire"
                        sleep(min(0.5, float(remaining)))
                return invoke(*args)

            with (
                patch.object(pool, "call", intercept),
                patch.object(runner, "invoke", dispatch),
            ):
                result = next_dispatch()
            if case == "expired":
                emit(
                    "expired_before_lookup",
                    outcome=result["outcome"],
                    epoch=result["epoch"],
                )
                assert result["outcome"] == "lost", result
                assert len(server.book) - start == 1 and len(probe.queries) == reads
                result = next_dispatch()
                assert int(result["epoch"]) == 2
            snap = api.get(path).raise_for_status().json()
            task = int(snap["task"]["task_id"])
            events = [
                row[0]
                for row in admin.execute(
                    "SELECT kind FROM event WHERE task_id=%s ORDER BY event_id", (task,)
                )
            ]
            ledger = admin.execute(
                "SELECT purpose,outcome FROM model_call WHERE task_id=%s ORDER BY request_no",
                (task,),
            ).fetchall()
            calls = admin.execute(
                """SELECT started_at IS NOT NULL,result_hash IS NOT NULL,consumed_by IS NOT NULL,wait_version
                       FROM tool_call WHERE task_id=%s ORDER BY step_no""",
                (task,),
            ).fetchall()
            emit(
                case,
                outcome=result["outcome"],
                state=snap["state"],
                posts=len(server.book) - start,
                queries=len(probe.queries) - reads,
                feedbacks=len(probe.feedback) - feedbacks,
                ledger=ledger,
                tools=calls,
                events=events,
                budget=snap["budget"],
            )
            assert result["outcome"] == outcome
            assert len(server.book) - start == len(ledger) == posts
            assert len(probe.queries) - reads == queries
            assert events.count("task.done") == int(outcome == "done")
            if outcome == "done":
                assert snap["answer"]
            else:
                assert not snap["answer"]
            if case in ("unknown", "foreign", "correct"):
                browser_check(case, snap["root_id"])
            if case == "unknown":
                assert (
                    calls == [(True, False, False, 1)]
                    and snap["state"] == "waiting"
                    and snap["blocked"]["code"] == "tool_waiting"
                )
                assert not runner.run_once(pool, db, gateway, store)
                assert events[-1] == "task.waiting" and "task.failed" not in events
                command(path + "/cancel", snap["allowed_actions"][0])
            elif case == "cancel":
                assert snap["state"] == "cancelled"
            elif case == "correct":
                assert (
                    snap["answer"] == "12345678"
                    and len(calls) == 2
                    and all(row[2] for row in calls)
                )
                assert (
                    "invalid_arguments" in probe.posts[-2][1]["messages"][-1]["content"]
                )
            elif case == "empty":
                assert "not_found" in probe.posts[-1][1]["messages"][-1]["content"]
            elif case == "loop":
                assert snap["budget"] is None and len(calls) == 6
                assert admin.execute(
                    "SELECT used FROM execution_budget WHERE task_id=%s", (task,)
                ).fetchone() == (13,)
            elif case == "summary_failed":
                assert snap["history"][0]["message"] == "填充" + "x" * 665
                assert not admin.execute("SELECT 1 FROM context_summary").fetchone()
                assert [r[0] for r in ledger] == ["initial", "summary"]
            return snap

        initial = trial("correct", "done", 1, 3)
        second = trial("empty", "done", 1, 2, initial["conversation_id"])
        assert second["history"][0]["activity"] == initial["activity"]
        finished = [
            a["tool"] for a in second["activity"] if a["kind"] == "tool.finished"
        ]
        assert len(finished) == 1 and finished[0]["error"] == "not_found"
        for case in ("foreign", "write"):
            trial(case, "tool_denied")
        for case in ("wrong_id", "missing", "length"):
            trial(case, "model_incomplete")
        trial("tamper", "invalid_candidate")
        trial("feedback", "invalid_candidate", 1)
        trial("repeat", "model_incomplete", 1, 2)
        # Give the 13-step conversation room without weakening the separate
        # 2048-token context exhaustion case below.
        scope = Scope(1, 1, 1, 1)
        binding = admin.execute(
            "SELECT binding_ref,content_hash FROM resource_version WHERE (scope_id,resource_id,version)=(1,%s,%s)",
            (expert.model_id, expert.model_version),
        ).fetchone()
        original_expert = expert
        expert = publish(
            admin, scope, gateway.broker, gateway.broker.resolve(scope, *binding),
            name="多步查询", context_limit=8192, tools=tools,
        )
        trial("loop", "done", 6, 7)
        expert = original_expert
        trial("cancel", "lost")
        trial("unknown", "waiting", 1)
        older = trial("history", "done")
        trial("summary_failed", "context_full", 1, 2, older["conversation_id"])
        trial("expired", "done", 1, 2)
        trial("revoke", "tool_denied")
        redacted = api.get("tasks/" + second["root_id"]).raise_for_status().json()
        for turn in (*redacted["history"], redacted):
            assert all(not a["tool"] for a in turn["activity"])
        emit("revoked_display", current_hidden=True, prior_hidden=True)
        emit(
            "PASS",
            mode="controlled",
            posts=len(probe.posts),
            queries=len(probe.queries),
        )


if __name__ == "__main__":
    run()

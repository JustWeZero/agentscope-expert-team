"""Exercise the shipped API, guest, tool, database, object store and UI on isolated data."""

import json
import os
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import httpx
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parents[1] / "P1-14")]
from browser import login
from lab13 import emit, lab
from deploy.dev.model import deepseek_file
from onsite import posts
from peer import Handler

from app import runner, tools
from app.checkpoints import State
from app.models.gateway import assistant_hash
from contracts.tools import ReadTool

TOOL = ReadTool(
    name="read_record",
    description="读取指定记录的一个字段，返回该字段的真实内容。",
    object_id="lab",
    fields=("short", "details", "empty"),
    display_fields=("short", "details", "empty"),
)
HIDDEN = ReadTool(
    name="other_record", description="不可用", object_id="private", fields=("other",)
)
NOTE = "我先查询记录。"


def reply(self):
    s = self.server
    assert self.headers["Authorization"] == "Bearer " + s.secret
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    rid = str(uuid4())
    s.book.append((self.headers["X-Client-Request-Id"], rid))
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream")
    self.send_header("X-Request-ID", rid)
    self.end_headers()

    def chunk(delta=None, end=None):
        doc = {"model": s.model, "id": "chatcmpl-" + rid, "choices": []}
        if delta is None:
            doc["usage"] = {
                "prompt_tokens": 5,
                "completion_tokens": 3,
                "total_tokens": 8,
            }
        else:
            doc["choices"].append({"index": 0, "delta": delta, "finish_reason": end})
        self.wfile.write(("data: " + json.dumps(doc) + "\n\n").encode())

    last = body["messages"][-1]
    if not body.get("tools"):
        chunk({"content": "摘要。"})
        if s.scenario == "summary_failed":
            return
        chunk({}, "stop")
    elif "填充" in last["content"] and last["role"] == "user":
        chunk({"content": "已记住。"}, "stop")
    elif (
        last["role"] == "tool"
        and s.scenario != "repeat"
        and (s.scenario != "loop" or len(s.book) - s.loop_start >= 7)
        and "invalid_arguments" not in last["content"]
    ):
        output = json.loads(last["content"])
        chunk({"content": output.get("value", "未找到").split()[0]}, "stop")
    else:
        field = "details" if "details" in last["content"] else "short"
        args = {"object_id": "lab", "field": field}
        if s.scenario == "foreign":
            args["object_id"] = "private"
        elif s.scenario == "write":
            args["action"] = "write"
        elif s.scenario == "correct" and last["role"] != "tool":
            args["field"] = 3
        elif s.scenario == "empty":
            args["field"] = "empty"
        raw = json.dumps(args, separators=(",", ":"))
        cid = "call-repeat" if s.scenario == "repeat" else uuid4().hex
        chunk(
            {
                "content": NOTE,
                "tool_calls": [
                    {
                        "index": 0,
                        "type": "function",
                        "id": cid,
                        "function": {"name": TOOL.name, "arguments": raw[:6]},
                    }
                ],
            }
        )
        tail = {"index": 0, "function": {"arguments": raw[6:]}}
        if s.scenario == "wrong_id":
            tail["id"] = "other"
        chunk(
            {"tool_calls": [tail]}, "length" if s.scenario == "length" else "tool_calls"
        )
    chunk()
    if s.scenario != "missing":
        self.wfile.write(b"data: [DONE]\n\n")


def question(field):
    return f"请实际调用 read_record 工具一次，查询 object_id 为 lab 的 {field} 字段。读取工具返回的内容，只回答其中开头的八位数字编号，不要猜测。"


class Probe:
    def __init__(self, db, store):
        self.db, self.store = db, store
        self.audit = []
        self.posts = []
        self.sizes = []
        self.queries = []
        self.feedback = []
        self.scenario = "ok"

    def attach(self, stack, gateway):
        gateway.audit = lambda *r: self.audit.append(r)
        measure = runner.prompt_size

        async def measure_prompt(broker, route, expert, prompt, limit):
            size = await measure(broker, route, expert, prompt, limit)
            self.sizes.append(
                [
                    prompt.purpose,
                    len(prompt.history),
                    len(prompt.tools),
                    len(prompt.exchanges),
                    size,
                ]
            )
            return size

        stack.enter_context(patch.object(runner, "prompt_size", measure_prompt))
        send = httpx.AsyncClient.send
        lookup = tools.lookup
        feedback = runner.feedback

        async def record(client, request, *a, **kw):
            if request.url.path.endswith("/chat/completions"):
                self.posts.append(
                    (
                        request.headers["X-Client-Request-Id"],
                        json.loads(request.content),
                    )
                )
            return await send(client, request, *a, **kw)

        def read(*args):
            # Independent committed view before accessing any downstream record.
            assert self.db.execute("""SELECT 1 FROM tool_call tc JOIN checkpoint c
                USING(scope_id,task_id,attempt_no,call_path,step_no,request_id,reply_id)
                WHERE tc.started_at IS NOT NULL AND tc.finished_at IS NULL AND tc.wait_version IS NULL""").fetchone()
            start = perf_counter()
            try:
                if self.scenario == "unknown":
                    raise TimeoutError
                return lookup(*args)
            finally:
                self.queries.append((perf_counter() - start) * 1000)

        def deliver(pool, handle, state):
            (p,) = state.pending
            row = self.db.execute(
                """SELECT result_hash FROM tool_call tc JOIN checkpoint c
                ON (tc.task_id,tc.step_no+1)=(c.task_id,c.step_no)
                WHERE tc.reply_id=%s AND tc.call_id=%s AND tc.consumed_by IS NULL""",
                (state.reply_id, p.id),
            ).fetchone()
            assert row == (sha256(state.receipts[p.id].encode()).digest(),)
            start = perf_counter()
            result = feedback(pool, handle, state)
            self.feedback.append((perf_counter() - start) * 1000)
            return result

        stack.enter_context(patch.object(httpx.AsyncClient, "send", record))
        stack.enter_context(patch.object(tools, "lookup", read))
        stack.enter_context(patch.object(runner, "feedback", deliver))

    def reconcile(self, case, view, code, elapsed, prior):
        task = int(view["task"]["task_id"])
        db = self.db
        rows = db.execute(
            """SELECT m.request_id::text,m.provider_request_id,m.generation_id,m.purpose,m.step_no,
                 m.input_tokens,m.output_tokens,m.outcome,c.request_id IS NOT NULL,o.final_request_id IS NOT NULL,
                 extract(epoch FROM m.finished_at-m.started_at)*1000,m.response_hash
                FROM model_call m LEFT JOIN checkpoint c USING(scope_id,task_id,request_id)
                LEFT JOIN expert_output o ON m.request_id=o.final_request_id WHERE m.task_id=%s ORDER BY m.request_no""",
            (task,),
        ).fetchall()
        calls = db.execute(
            """SELECT call_id,reply_id,result_hash,consumed_by::text FROM tool_call WHERE task_id=%s""",
            (task,),
        ).fetchall()
        events = [
            r[0]
            for r in db.execute(
                "SELECT kind FROM event WHERE task_id=%s ORDER BY event_id", (task,)
            )
        ]
        assert (
            events.count("task.done") == 1
            and events.count("tool.started")
            == events.count("tool.finished")
            == len(calls)
            == 1
        )
        assert (
            events.index("tool.started")
            < events.index("tool.finished")
            < events.index("task.done")
        )
        assert [r[3] for r in rows] == (
            ["initial", "continuation"]
            if case == "A"
            else ["initial", "summary", "continuation"]
        )
        assert all(r[7] == "completed" and r[8] for r in rows)
        assert [r[9] for r in rows] == [False] * (len(rows) - 1) + [True]
        assert len(self.queries) == len(self.feedback) == 1
        payloads = [dict(self.posts)[r[0]] for r in rows]
        assert all(
            p.get("tools") == [TOOL.declaration()] for p in (payloads[0], payloads[-1])
        )
        assert code not in json.dumps(payloads[:-1])
        assistant, result = payloads[-1]["messages"][-2:]
        (call,) = assistant["tool_calls"]
        assert assistant_hash(assistant) == rows[0][-1]
        assert (
            result["role"] == "tool"
            and result["tool_call_id"] == call["id"] == calls[0][0]
        )
        assert sha256(result["content"].encode()).digest() == calls[0][2]
        assert (
            code in result["content"]
            and code in view["answer"]
            and rows[-1][0] == calls[0][3]
        )
        assert view["answer"].count(code) == 1 and not view["progress"]
        states = []
        for step, key, digest, size in db.execute(
            """SELECT r.step_no,o.object_key,encode(o.sha256,'hex'),o.bytes FROM object_ref r
                   JOIN stored_object o USING(scope_id,task_id,object_key) WHERE task_id=%s AND logical_name='state' ORDER BY step_no""",
            (task,),
        ):
            state = State.model_validate_json(self.store.get(key, digest, size))
            assert (
                state.reply_id == calls[0][1]
                and state.remaining is None
                and state.remaining_ms is None
            )
            states.append(state)
        assert len(states) == events.count("step.completed") == len(rows) + 1
        assert (
            states[0].pending
            and not states[0].receipts
            and states[0].context["transcript"] == [assistant]
        )
        assert (
            states[1].receipts == {call["id"]: result["content"]}
            and states[1].pending == states[0].pending
        )
        assert states[-1].results == states[1].receipts and not states[-1].pending
        if case == "B":
            assert "tools" not in payloads[1] and "tool_calls" not in str(payloads[1])
            assert (
                states[2].receipts == states[1].receipts
                and states[2].pending == states[1].pending
            )
            assert events.count("context.compacted") == 1 and len(view["history"]) == 1
            assert (
                code not in db.execute("SELECT body FROM context_summary").fetchone()[0]
            )
        stats = view["stats"]
        assert [stats["input_tokens"], stats["output_tokens"]] == [
            sum(r[i] for r in rows) for i in (5, 6)
        ]
        assert view["context"]["used"] == sum(rows[-1][5:7])
        assert view["context"]["cumulative"] == prior + sum(sum(r[5:7]) for r in rows)
        emit(
            case,
            task=task,
            requests=[
                {
                    "gateway": r[0],
                    "provider": r[1],
                    "generation": r[2],
                    "purpose": r[3],
                    "step": r[4],
                    "tokens": r[5:7],
                    "ms": round(float(r[10]), 3),
                    "final": r[9],
                }
                for r in rows
            ],
            queries=len(calls),
            declarations=len(payloads[0]["tools"]),
            measured=self.sizes,
            call_id_matched=call["id"] == result["tool_call_id"],
            answer_count=1,
            paired=True,
            random_answer_matched=True,
            absent_before_read=True,
            checkpoints=len(states),
            context=view["context"],
            events=events,
            query_ms=self.queries.pop(),
            feedback_ms=self.feedback.pop(),
            total_ms=elapsed,
        )


def sample(mode):
    if mode == "deepseek":
        # This route uses the conservative byte estimator. Keep the same
        # small lab window while avoiding a competing instruction in history.
        return ("星轨观测记录只用于测试。" * 16, "校验记录。" * 28)
    if mode == "controlled":
        return ("x" * 650, "x" * 585)
    return (" ping" * 760, " ping" * 570)


def history_question(mode):
    history, _ = sample(mode)
    if mode == "deepseek":
        return (
            "【B 压缩测试】下面是上一轮的存档材料，请用一句话概括。材料结束后本轮任务即结束。\n"
            + history
        )
    return "请只回复已记住，无需调用工具。填充：" + history


def run(mode):
    from contextlib import ExitStack

    assert mode in ("controlled", "live", "deepseek") and __debug__
    if mode == "live" and deepseek_file() is not None:
        mode = "deepseek"
    before = posts() if mode == "live" else 0
    a, b = [str(secrets.randbelow(90000000) + 10000000) for _ in range(2)]
    key_file = (
        (deepseek_file() or os.environ["P111_TEST_KEY_PATH"])
        if mode == "deepseek"
        else None
    )
    _, filler = sample(mode)
    records = [
        (TOOL, {"short": a, "details": b + " " + filler}),
        (HIDDEN, {"other": "private"}),
    ]
    with ExitStack() as stack:
        admin, db, pool, gateway, store, _expert, server, api, accounts, _ = (
            stack.enter_context(
                lab(
                    "live" if key_file else mode,
                    tools=records,
                    deepseek_key_file=key_file,
                )
            )
        )
        admin.execute(
            "UPDATE preset_tool SET revoked_at=clock_timestamp() WHERE tool_id IN (SELECT resource_id FROM resource WHERE name=%s)",
            (HIDDEN.name,),
        )
        if server:
            stack.enter_context(patch.object(Handler, "reply", reply))
        probe = Probe(admin, store)
        probe.attach(stack, gateway)
        stack.enter_context(pool)
        thread = stack.enter_context(ThreadPoolExecutor(1))
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch()
        page = browser.new_page()
        base = api.split("api/v1")[0]
        login(page, base, accounts["owner"])
        test = page.get_by_test_id

        def send(message):
            test("message").fill(message)
            start = perf_counter()
            with page.expect_response(api + "tasks") as posted:
                test("send").click()
            root = posted.value.json()["root_id"]
            page.wait_for_url(base + "?task=" + root)
            result = thread.submit(runner.run_once, pool, db, gateway, store).result()
            view = page.request.get(api + "tasks/" + root).json()
            emit(
                "execution",
                outcome=result["outcome"],
                state=view["state"],
                stats=view["stats"],
                ledger=admin.execute(
                    "SELECT purpose,outcome FROM model_call ORDER BY started_at"
                ).fetchall(),
            )
            assert view["state"] == "done", view["blocked"]
            expect(test("answer")).to_have_text(view["answer"], timeout=15000)
            expect(test("answer")).to_have_count(1)
            return view, (perf_counter() - start) * 1000

        for case, field, code in (("A", "short", a), ("B", "details", b)):
            prior = 0
            if case == "B":
                page.get_by_role("button", name="新对话", exact=True).first.click()
                older, _ = send(history_question(mode))
                prior = older["context"]["used"]
                assert not older["context"]["compressions"]
            probe.sizes.clear()
            view, elapsed = send(question(field))
            emit(
                "projection", scenario=case, kinds=[a["kind"] for a in view["activity"]]
            )
            expect(test("tool-progress").last).to_contain_text("工具已返回")
            if server:
                expect(test("intermediate")).to_contain_text(NOTE)
            assert probe.sizes[0][2:4] == [1, 0] and probe.sizes[-1][2:4] == [1, 2]
            if case == "B":
                assert (
                    probe.sizes[0][-1] < 2048 * 0.7 <= probe.sizes[1][-1]
                    and probe.sizes[1][3] == 2
                )
            probe.reconcile(case, view, code, elapsed, prior)
            activity = view["activity"]
            stages = [a for a in activity if a["kind"] == "step.completed"]
            assert [a["purpose"] for a in stages] == (
                ["initial", "continuation"]
                if case == "A"
                else ["initial", "summary", "continuation"]
            )
            assert [a["step_no"] for a in stages] == (
                [1, 3] if case == "A" else [1, 3, 4]
            )
            assert (
                stages[0]["tool"]["name"] == TOOL.name
                and stages[0]["tool"]["value"] is None
            )
            start, finish = [a for a in activity if a["kind"].startswith("tool.")]
            assert start["tool"]["value"] is None
            assert (
                finish["tool"]["field"] == field
                and finish["tool"]["value"] == records[0][1][field]
            )
            assert "call_id" not in str(activity) and "arguments" not in str(activity)
            expect(test("tool-progress")).to_have_count(2)
            expect(test("tool-result")).to_contain_text(code)
            expect(test("tool-toggle")).to_be_enabled()
            test("tool-toggle").click()
            expect(test("tool-result")).to_be_hidden()
            expect(test("answer")).to_be_visible()
            test("tool-toggle").click()
            expect(test("tool-result")).to_be_visible()
            page.reload()
            expect(test("answer")).to_have_text(view["answer"])
            expect(test("tool-result")).to_contain_text(code)
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            page.set_viewport_size({"width": 1366, "height": 850})
            emit(
                "trace",
                scenario=case,
                stages=[a["purpose"] for a in stages],
                full_result=True,
                collapse=True,
                refresh=True,
                width=390,
            )
        rows = admin.execute(
            "SELECT request_id::text,provider_request_id,generation_id FROM model_call ORDER BY started_at"
        ).fetchall()
        assert len(rows) == 6 and all(len(set(col)) == 6 for col in zip(*rows))
        assert [post[0] for post in probe.posts] == [r[0] for r in rows]
        assert probe.audit == [
            item
            for rid, pid, _ in rows
            for item in (("post", rid, None, None), ("response", rid, 200, pid))
        ]
        if server:
            assert server.book == [r[:2] for r in rows]
        elif mode == "live":
            assert posts() - before == len(rows)
        else:
            assert all(r[1] and r[2] for r in rows)
        browser.close()
        emit(
            "PASS",
            mode=mode,
            posts=len(rows),
            includes_history=1,
            vllm_access_log=mode == "live",
            official_deepseek=mode == "deepseek",
            ledger=len(rows),
            queries=2,
            finals=3,
            refresh=True,
            chromium=browser.version,
        )


if __name__ == "__main__":
    run(sys.argv[1])

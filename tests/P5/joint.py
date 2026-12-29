import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e/external")]
from mixed import business, members, publish, request, submit, warehouse
from entries import RUN, lab, targets
from live import publish as native
from scopes import write
from app.scheduler import query


def model(self):
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    assert self.authorized()
    self.send_response(200)
    if self.path == "/tokenize":
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.send({"count": 512, "max_model_len": 8192}, document=True)
        return
    self.server.book.append(body)
    self.send_header("X-Request-ID", uuid4().hex)
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    if not body.get("tools") and body["messages"][-1]["role"] == "assistant":
        entries = json.loads(body["messages"][-1]["content"])
        lines = []
        for item in entries:
            value = (
                str(json.loads(item["text"])["quantity"]) + " 件"
                if "text" in item
                else {
                    "timed_out": "作业到期，缺少结果",
                    "stopped": "已停止跟踪，缺少结果",
                    "remote_cancelled": "远端已取消，缺少结果",
                }.get(item["state"], "未能取得结果")
            )
            lines.append(f"{item['job_id']}（版本 {item['version']}）{value}")
        return lab.original_chat(
            self, "gen_" + uuid4().hex, "盘点结果\n" + "\n".join(lines), None, body["stream"]
        )
    receipts = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
    handles = [r["job_id"] for r in receipts if r.get("kind") == "job_handle"]
    if body.get("tools"):
        declared = {t["function"]["name"]: t["function"] for t in body["tools"]}
        fields = declared["start_job"]["parameters"]["properties"]["arguments"]["properties"]
        assert set(fields) == {"quantity"}
    step = len(receipts)
    if step == 0:
        calls = [("start_job", {"arguments": {"quantity": n}}) for n in (3, 4, 5)]
    elif step == 3:
        calls = [("ask_user", {"question": "请确认盘点区域，三个仓库将按此范围汇总。"})]
    elif step == 4:
        calls = [("read_job", {"job_id": job}) for job in reversed(handles)]
    else:
        reports = [r for r in receipts if r.get("kind") == "job_result"]
        summary = "、".join(str(json.loads(r["text"])["quantity"]) + " 件" for r in reports)
        return lab.original_chat(
            self, "gen_" + uuid4().hex, "已核对出库单，分别为" + summary + "。", None, body["stream"]
        )
    items = [
        dict(
            index=i,
            id="inv_" + uuid4().hex,
            type="function",
            function=dict(name=name, arguments=json.dumps(args)),
        )
        for i, (name, args) in enumerate(calls)
    ]
    generation = "gen_" + uuid4().hex
    for delta, finish in (
        ({"role": "assistant", "content": "", "tool_calls": items}, None),
        ({}, "tool_calls"),
    ):
        self.send(
            dict(
                id=generation,
                model=self.server.model,
                choices=[dict(index=0, delta=delta, finish_reason=finish)],
            )
        )
    self.wfile.write(b"data: [DONE]\n\n")


def setup(state, peer):
    lab.dual.slot(state.admin)
    ref = publish(state.user, peer, mode="jobs")
    _, target = native(
        state,
        kind="native",
        name="区域盘点专员",
        job_connection=ref,
        tools=[{"name": t} for t in ("start_job", "read_job", "ask_user")],
        instructions="分别提交三个盘点作业。待用户确认区域后读取结果，逐项说明完成或缺失情况。",
    )
    _, receipt = submit(state.user, target | {"mode": "mention"}, "盘点三个仓库的出库单。")
    return receipt["root_id"], ref


def rows(state, root):
    return state.admin.execute(
        """SELECT operation_id,job_id,state,remote_id,poll_count,error FROM external_job
           WHERE root_id=%s ORDER BY operation_id""",
        (int(root),),
    ).fetchall()


def run():
    with (
        warehouse("jobs") as peer,
        members() as state,
        targets(peer),
        patch.object(lab.Handler, "reply", model),
    ):
        root, ref = setup(state, peer)
        print("admitted", root, flush=True)
        try:
            RUN(state.db, state.admin, state.gateway, state.store, root, outcome="waiting")
            jobs = rows(state, root)
            print("waiting", jobs, flush=True)
            assert len(jobs) == 3 and all(j[2] == "accepted" for j in jobs)
            assert len(business(peer)) == 3
            assert not state.admin.execute("SELECT 1 FROM active_leases").fetchone()
            (q,) = request(state.user, "questions")["questions"]
            for op, job, *_ in reversed(jobs):
                peer.complete(op)
            limit = time.monotonic() + 20
            while not all(j[2] == "succeeded" for j in rows(state, root)):
                assert time.monotonic() < limit
                asyncio.run(query.run_once(state.db))
                time.sleep(0.12)
            assert request(state.user, "questions")["questions"] == [q]
            print("results", rows(state, root), flush=True)
            result = request(state.user, f"jobs/{jobs[-1][1]}/result")
            assert "quantity" in result["text"]
            answer = {
                k: q[k]
                for k in ("root_id", "task_id", "attempt_no", "revision_no", "question_id", "wait_version")
            }
            answer.update(command="reply", answer="北区")
            path = f"tasks/{root}/replies"
            write(state.user, path, answer)
            write(state.user, path, answer, 409)
            RUN(state.db, state.admin, state.gateway, state.store, root, outcome="done", recovered=True)
            assert len([e for e in business(peer) if e["posted"]]) == 3
            assert len([e for e in business(peer) if e["tool"] == "read"]) == 3
            print("PASS", request(state.user, f"tasks/{root}")["state"])
        finally:
            print("history", rows(state, root), [e["tool"] for e in business(peer)], len(state.model.book))


if __name__ == "__main__":
    import logging

    logging.disable(logging.INFO)
    run()

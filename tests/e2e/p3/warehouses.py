"""Two concurrent sandbox workers, a fresh process on resume, and one final delivery."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tests/P3-06"))
from decisions import create, emit, lab, members, request, rows, step, supervisor
from scopes import once, write
from app.scheduler import queue

sys.path.insert(0, str(ROOT / "tests/P3-07"))
from browser07 import api

DATE = "2026-12-01"


@contextmanager
def endpoint(user):
    previous = user.base_url
    with api() as (url, pid):
        user.base_url = url + "/api/v1/"
        try:
            yield pid
        finally:
            user.base_url = previous


@contextmanager
def restart(user):
    """Discard the API process that served the outstanding question."""
    with endpoint(user) as before:
        (question,) = request(user, "questions")["questions"]
    with endpoint(user) as after:
        assert before != after
        (recovered,) = request(user, "questions")["questions"]
        assert question == recovered
        emit("api_restart", before=before, after=after, task=question["task_id"])
        yield recovered


def claim(state, root):
    holder = lab.dual.slot(state.admin)
    # A just-published dispatch may not yet be visible to a nonblocking scan.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        offer = queue.scan(state.db, holder)
        if offer:
            assert offer.message.root_id == root, (offer, rows(state, root))
            ticket = queue.claim(state.db, holder, offer, timedelta(seconds=120))
            if ticket:
                assert queue.apply(state.db, holder, ticket, "start")
                return ticket
        time.sleep(0.05)
    raise AssertionError(("dispatch unavailable", rows(state, root)))


def run(state, ticket, outcome, *, external=False):
    body = dict(dsn=state.dsn, ticket=ticket.model_dump(mode="json"), outcome=outcome, external=external)
    env = {
        name: os.environ[name]
        for name in (
            "SystemRoot",
            "PATH",
            "USERPROFILE",
            "HOME",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "DOCKER_CONFIG",
            "TEST_URL",
            "TEST_P112_BUCKET",
            "RUSTFS_ACCESS_KEY",
            "RUSTFS_SECRET_KEY",
            "AET_MASTER_KEY",
            "AET_MODEL_TARGETS",
            "AET_MCP_ENDPOINTS",
            "AET_FILES_ENDPOINT",
            "AET_FILES_BUCKET",
            "AET_FILES_ACCESS_KEY",
            "AET_FILES_SECRET_KEY",
        )
        if name in os.environ
    }
    env["AET_TEST_RUNNER_IMAGE"] = (
        (ROOT / "deploy/runner/offline/runner-amd64.id").read_text().strip()
    )
    env["OPENBLAS_NUM_THREADS"] = "1"
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(HERE / "worker.py")],
        input=json.dumps(body),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=180,
    )
    if result.returncode:
        raise AssertionError(result.stderr[-2000:])
    report = json.loads(result.stdout.splitlines()[-1])
    emit("worker", **report)
    return report


def submit(state, target, message):
    preview = request(state.user, "chat/preview", target)
    return write(
        state.user,
        "tasks",
        dict(
            **target,
            command="submit",
            message=message,
            fingerprint=preview["fingerprint"],
        ),
    )


def model(state, ref):
    def respond(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.authorized()
        self.send_response(200)
        if self.path == "/tokenize":
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.send({"count": 384, "max_model_len": 8192}, document=True)
            return
        self.server.book.append(body)
        self.send_header("X-Request-ID", uuid4().hex)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        messages = body["messages"]
        text = str(messages)
        call = None
        if "主管分工与回执" in text:
            if "乙仓实有" not in text and "甲仓实有" not in text:
                answer = dict(
                    action="delegate",
                    **step("甲仓", ref),
                    additional_steps=[step("乙仓", ref)],
                )
            elif "甲仓实有" not in text or "乙仓实有" not in text:
                answer = dict(action="wait")
            else:
                answer = DATE + " 甲仓实有7件，乙仓实有12件，乙仓多5件。"
        elif "清点甲仓" in text:
            if not any(m["role"] == "tool" for m in messages):
                call = dict(
                    name="ask_user",
                    arguments=json.dumps({"question": "甲仓盘点日期？"}),
                    call_id="q_" + uuid4().hex,
                )
                answer = "待确认日期"
            else:
                assert DATE in text
                answer = "甲仓实有7件，日期" + DATE
        elif "清点乙仓" in text:
            answer = "乙仓实有12件，日期" + DATE
        else:
            answer = "另一个目标已完成"
        if isinstance(answer, dict):
            answer = json.dumps(answer, ensure_ascii=False)
        lab.original_chat(self, "msg_" + uuid4().hex, answer, call, body["stream"])

    return patch.object(lab.Handler, "reply", respond)


def exercise(state):
    create(state)
    ref = dict(origin="personal", id=state.aid, version=1)
    selected = supervisor(
        state,
        ref,
        team=dict(steps=[dict(key=k, candidate=ref) for k in ("甲仓", "乙仓")]),
    )
    root = submit(state, selected, "比较甲仓与乙仓的同日库存。")["root_id"]
    user, db = state.user, state.admin
    with model(state, ref):
        run(state, claim(state, root), "waiting")
        a, b = claim(state, root), claim(state, root)
        assert [s for _, s in rows(state, root)] == ["waiting", "running", "running"]
        assert db.execute(
            "SELECT count(distinct instance_id) FROM task_instance"
        ).fetchone() == (2,)
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(run, state, a, "waiting")
            run(state, b, "done")
            first = pending.result()
        assert [s for _, s in rows(state, root)] == ["ready", "waiting", "done"], rows(
            state, root
        )
        run(state, claim(state, root), "waiting")
        assert not db.execute("SELECT FROM active_leases").fetchone()
        with restart(user) as q:
            assert q["task_id"] == a.offer.message.task_id
            other = submit(state, state.selection, "独立任务")["root_id"]
            run(state, claim(state, other), "done")
            assert request(user, "tasks/" + other)["state"] == "done"
            reply = {
                k: q[k]
                for k in (
                    "root_id",
                    "revision_no",
                    "task_id",
                    "attempt_no",
                    "question_id",
                    "wait_version",
                )
            }
            reply.update(command="reply", answer=DATE)
            key = once()
            path = f"tasks/{root}/replies"
            assert write(user, path, reply, key=key) == write(
                user, path, reply, key=key
            )
            write(user, path, reply, 409)
        resumed = claim(state, root)
        assert resumed.offer.message.task_id == a.offer.message.task_id
        last = run(state, resumed, "done")
        assert first["pid"] != last["pid"] and last["epoch"] == "2"
        run(state, claim(state, root), "done")
    finals = db.execute("""SELECT o.body FROM expert_output o JOIN supervisor_plan p USING(scope_id,task_id)
                       WHERE o.final_request_id IS NOT NULL""").fetchall()
    assert len(finals) == 1 and "多5件" in finals[0][0], finals
    assert db.execute(
        "SELECT count(*) FROM model_call WHERE task_id=%s",
        (int(b.offer.message.task_id),),
    ).fetchone() == (1,)
    assert [s for _, s in rows(state, root)] == ["done"] * 3
    emit(
        "warehouses",
        instances=2,
        independent=True,
        other_goal=other,
        resumed="甲仓",
        unchanged_calls=1,
        finals=1,
        status="PASS",
    )


if __name__ == "__main__":
    with members() as state:
        exercise(state)

import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hmac import digest
from unittest.mock import patch
from uuid import uuid4
from urllib.parse import urlsplit

import httpx
from psycopg import sql
from psycopg.conninfo import make_conninfo

from joint import ROOT, business, lab, members, model, request, rows, setup, targets, warehouse, write
from warehouses import run as run_worker
from app.worker import Worker
from contracts.callbacks import signing_input


def emit(event, **details):
    print(json.dumps(dict(event=event, **details), default=str, ensure_ascii=False), flush=True)


def role(state, name, grant=None):
    password = secrets.token_urlsafe(28)
    command = "CREATE" if grant else "ALTER"
    state.admin.execute(
        sql.SQL(command + " ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(name), sql.Literal(password))
    )
    if grant:
        state.admin.execute((ROOT / "db" / grant).read_text("utf8"))
    return make_conninfo(state.dsn, user=name, password=password)


@contextmanager
def service(module, env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    addr = f"http://127.0.0.1:{port}"
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        module,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-access-log",
        "--log-level",
        "warning",
    ]
    if module.endswith("factory"):
        command.append("--factory")
    process = subprocess.Popen(command, cwd=ROOT, env={**os.environ, **env})
    try:
        end = time.monotonic() + 35
        while True:
            try:
                if httpx.get(addr, trust_env=False, timeout=1).status_code in (200, 404):
                    break
            except httpx.TransportError:
                pass
            assert process.poll() is None and time.monotonic() < end, module
            time.sleep(0.15)
        emit("started", module=module, pid=process.pid, address=addr)
        yield addr
    finally:
        process.terminate()
        process.wait(15)


@contextmanager
def scheduler(env):
    with (
        service("app.scheduler:factory", env) as url,
        Worker(
            url,
            env["SANDBOX_KEY"],
            isolation="sandbox",
            pool_id=uuid4(),
            slot_id=uuid4(),
            agent_ready=True,
        ) as worker,
    ):
        yield worker


def run(state, ticket, outcome, *workers):
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(run_worker, state, ticket, outcome)
        while not task.done():
            try:
                return task.result(3)
            except TimeoutError:
                assert all(worker.heartbeat() for worker in workers)
        return task.result()


def claim(worker, root):
    assert worker.heartbeat()
    offer = worker.offer()
    if not offer:
        return None
    assert offer.message.root_id == root
    ticket = worker.claim(offer)
    if ticket:
        assert worker.start(ticket)
    return ticket


def callback(url, ref, secret, job, seq, *, spoof=False, extra=None):
    op, _, _, remote, *_ = job
    cid, version = ref["id"], ref["version"]
    now = str(int(time.time()))
    raw = json.dumps(
        dict(
            operation_id=str(op),
            remote_id=remote,
            sequence=seq,
            observation=dict(operation_id=str(op), id=remote, state="succeeded", **(extra or {})),
        )
    ).encode()
    mac = digest(bytes.fromhex(secret), signing_input(cid, version, now, raw), "sha256").hex()
    before = time.perf_counter()
    response = httpx.post(
        f"{url}/api/v1/job-callbacks/{cid}/{version}",
        content=raw,
        trust_env=False,
        headers={
            "Content-Type": "application/json",
            "X-Job-Timestamp": now,
            "X-Job-Signature": "0" * 64 if spoof else mac,
        },
    )
    emit(
        "callback",
        status=response.status_code,
        op=op,
        ms=1000 * (time.perf_counter() - before),
        request=response.headers.get("x-request-id"),
    )
    assert response.status_code == (403 if spoof else 204), response.text


def environment(state):
    return dict(
        SCHEDULER_DATABASE_URL=role(state, "aet_scheduler"),
        JOB_DATABASE_URL=role(state, "aet_jobs", "job_grants.sql"),
        SANDBOX_KEY=secrets.token_hex(24),
        WORKER_KEY=secrets.token_hex(24),
    )


def advance_fixture(db, root, job):
    with db.transaction():
        db.execute("ALTER TABLE question DISABLE TRIGGER fixed")
        db.execute("UPDATE question SET created_at=created_at-interval '25 hours' WHERE root_id=%s", (root,))
        db.execute("ALTER TABLE question ENABLE TRIGGER fixed")
        db.execute(
            "UPDATE execution_wait SET parked_at=parked_at-interval '25 hours' WHERE root_id=%s", (root,)
        )
        db.execute(
            "UPDATE external_job SET deadline_at=clock_timestamp()-interval '1 second' WHERE job_id=%s",
            (job,),
        )


def scenario():
    cancel_job = "--cancel-job" in sys.argv
    expiry = "--expire" in sys.argv or "--cancel-parent" in sys.argv
    with (
        warehouse("jobs") as peer,
        members() as state,
        targets(peer),
        patch.object(lab.Handler, "reply", model),
    ):
        env = environment(state)
        root, ref = setup(state, peer)
        secret = secrets.token_hex(32)
        env["AET_JOB_CALLBACKS"] = json.dumps(
            {f"{ref['id']}:{ref['version']}": dict(secret=secret, authoritative=True)}
        )
        user = state.user
        with service("app.api:app", env) as url, scheduler(env) as first:
            user.base_url = url + "/api/v1/"
            if "--early" in sys.argv:
                peer.early(urlsplit(url).port, ref, bytes.fromhex(secret))
            ticket = claim(first, root)
            a = run(state, ticket, "waiting", first)
            jobs = rows(state, root)
            emit("park", jobs=jobs)
            assert len(jobs) == 3 and all(j[2] in {"accepted", "running"} for j in jobs)
            assert not state.admin.execute("SELECT 1 FROM active_leases").fetchone()
            (q,) = request(user, "questions")["questions"]
            if "--early" in sys.argv:
                early = [e["early_status"] for e in business(peer) if e["posted"]]
                assert early == [425] * 3
                assert state.admin.execute(
                    "SELECT count(*) FROM external_job WHERE callback_seq=1"
                ).fetchone() == (3,)
                emit("early", responses=early)
            callback(url, ref, secret, jobs[2], 2, spoof=True)
            assert rows(state, root)[2][2] in {"accepted", "running"}
            peer.complete(jobs[2][0])
            callback(url, ref, secret, jobs[2], 2)
            callback(url, ref, secret, jobs[2], 2)
            assert rows(state, root)[2][2] == "succeeded"
            assert "quantity" in request(user, f"jobs/{jobs[2][1]}/result")["text"]
            assert request(user, "questions")["questions"] == [q]
        peer.complete(jobs[1][0])
        if expiry:
            advance_fixture(state.admin, root, jobs[0][1])
        elif not cancel_job and "--stop" not in sys.argv:
            peer.complete(jobs[0][0])
        with service("app.api:app", env) as url, scheduler(env) as second, scheduler(env) as third:
            user.base_url = url + "/api/v1/"
            if "--stop" in sys.argv:
                res = user.post(f"jobs/{jobs[0][1]}/stop", json={})
                assert res.is_success, res.text
                peer.complete(jobs[0][0])
                callback(url, ref, secret, jobs[0], 2)
            if cancel_job:
                result = user.post(f"jobs/{jobs[0][1]}/cancel", json={})
                assert result.is_success and result.json()["cancel_state"] == "requested", result.text
                assert rows(state, root)[0][2] in ("running", "accepted")
                peer.db.execute("UPDATE jobs SET state='remote_cancelled' WHERE op=?", (str(jobs[0][0]),))
            end = time.monotonic() + 45
            while any(j[2] in {"accepted", "running"} for j in rows(state, root)):
                assert time.monotonic() < end, rows(state, root)
                assert second.heartbeat() and third.heartbeat()
                time.sleep(0.4)
            emit("restart", jobs=rows(state, root))
            if cancel_job:
                assert rows(state, root)[0][2] == "remote_cancelled"
                assert len([e for e in business(peer) if e["tool"] == "stop"]) == 1
            (pending,) = request(user, "questions")["questions"]
            assert pending["question_id"] == q["question_id"]
            if expiry:
                assert rows(state, root)[0][2] == "timed_out"
                assert state.admin.execute(
                    "SELECT clock_timestamp()-created_at>interval '24 hours' FROM question"
                ).fetchone()[0]
            if "--cancel-parent" in sys.argv:
                action = {k: q[k] for k in ("task_id", "attempt_no", "revision_no")}
                action.update(command="cancel", stop_epoch=request(user, f"tasks/{root}")["stop_epoch"])
                write(user, f"tasks/{root}/cancel", action)
                peer.complete(jobs[0][0])
                callback(url, ref, secret, jobs[0], 3)
                assert not request(user, "questions")["questions"]
                assert request(user, f"tasks/{root}")["state"] == "cancelled"
                assert not second.offer() and not third.offer()
                emit("cancelled", jobs=rows(state, root))
                return
            callback(url, ref, secret, jobs[2], 2)
            assert not second.offer() and not third.offer()
            answer = {
                k: q[k]
                for k in ("root_id", "task_id", "attempt_no", "revision_no", "question_id", "wait_version")
            }
            answer.update(command="reply", answer="北区")
            path = f"tasks/{root}/replies"
            write(user, path, answer)
            write(user, path, answer, 409)
            before = time.perf_counter()
            with ThreadPoolExecutor(2) as pool:
                tickets = list(pool.map(lambda w: claim(w, root), [second, third]))
            (ticket,) = [t for t in tickets if t]
            emit("resumed", claim_ms=(time.perf_counter() - before) * 1000)
            b = run(state, ticket, "done", second, third)
            emit("delivered", total_ms=(time.perf_counter() - before) * 1000)
            assert a["pid"] != b["pid"]
            assert not second.offer() and not third.offer()
            if expiry:
                peer.complete(jobs[0][0])
                callback(url, ref, secret, jobs[0], 3)
            if expiry or "--stop" in sys.argv:
                assert state.admin.execute(
                    "SELECT late_state FROM external_job WHERE job_id=%s", (jobs[0][1],)
                ).fetchone() == ("succeeded",)
                assert not second.offer() and not third.offer()
            final = request(user, f"tasks/{root}")
            counts = state.admin.execute(
                """SELECT wait_version,resumed_epoch FROM execution_wait
                                      WHERE root_id=%s ORDER BY wait_version""",
                (int(root),),
            ).fetchall()
            emit(
                "final",
                state=final["state"],
                answer=final["answer"],
                waits=counts,
                jobs=rows(state, root),
                calls=business(peer),
            )
            assert counts == [(1, 2)]
            assert len([e for e in business(peer) if e["posted"]]) == 3
            assert final["state"] == ("partial" if cancel_job or expiry or "--stop" in sys.argv else "done")
            if cancel_job or expiry or "--stop" in sys.argv:
                assert any(
                    m["role"] == "user" and m["content"] == "北区" for m in state.model.book[-1]["messages"]
                )
                assert (
                    "缺少结果" in final["answer"] and "4 件" in final["answer"] and "5 件" in final["answer"]
                )


if __name__ == "__main__":
    logging.disable(logging.INFO)
    scenario()

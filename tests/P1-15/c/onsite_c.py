"""Crash a driver after a real tool result. Race two fresh sandbox processes."""

import argparse
import base64
import multiprocessing
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import copy
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "b"))
from onsite_b import (
    Handler,
    Probe,
    TOOL,
    emit,
    history_question,
    lab,
    posts,
    question,
    reply,
    runner,
    sample,
    tools,
)
from lab13 import Broker, Gateway, Store, lab_env, storage
from deploy.dev.model import deepseek_file

WORK = "records/seed.txt"
STOPS = {
    "A": 2,
    "B": 2,
    "summary": 3,
    "pending": 1,
    "during": "during",
    "uncommitted": "uncommitted",
    "completed": "completed",
    "sending": "sending",
    "intent": "intent",
    "revoked": 2,
    "missing": 2,
    "corrupt": 2,
    "outage": 2,
}


def crash(pipe, pool, dsn, password, route, secret, seed, stop):
    """Run the first lease in its own process. No graceful driver shutdown."""
    broker = Broker(
        route.mode,
        [(route, secret)],
        local_vllm_port=int(os.environ["AET_TEST_VLLM_PORT"])
        if route.provider == "local-vllm"
        else None,
    )
    store = Store(storage["client"](), os.environ["TEST_P112_BUCKET"])
    gateway = Gateway(broker, timeout=100)
    lookup, save, call = tools.lookup, runner.Checkpoints.save, pool.call
    counts = dict(queries=0, posts=0, feedback=0)
    files = {}
    put, get, begin = store.put, store.get, runner.Checkpoints.begin

    def halt():
        pipe.send(counts)
        os._exit(71)

    def read(*args):
        counts["queries"] += 1
        return lookup(*args)

    def audit(kind, *args):
        counts["posts"] += kind == "post"
        if kind == "response" and stop == "sending":
            halt()

    def intent(cp, step, *args, **kw):
        started = begin(cp, step, *args, **kw)
        if started and step == 3 and stop == "intent":
            halt()
        return started

    def upload(key, body):
        put(key, body)
        if counts["queries"] and stop == "during" and key.startswith("data/"):
            halt()

    def verify(key, digest, size):
        data = get(key, digest, size)
        if counts["queries"] and stop == "uncommitted" and key.startswith("manifest/"):
            halt()
        return data

    def send(op, **kw):
        counts["feedback"] += op == "feedback"
        result = call(op, **kw)
        if op == "open":
            handle, report = result
            counts["cid"] = report["cid"]
            call(
                "write", handle=handle, path=WORK, data=base64.b64encode(seed).decode()
            )
            files[WORK] = base64.b64decode(call("read", handle=handle, path=WORK))
            assert files[WORK] == seed
        return result

    def publish(cp, step, data, *args, **kw):
        if stop == "completed":
            halt()
        # Seed only the initial checkpoint, just like the P1-12 file producer.
        ok = save(cp, step, files if step == 1 else data, *args, **kw)
        if ok and step == stop:
            halt()
        return ok

    gateway.audit = audit
    with (
        psycopg.connect(dsn, password=password, autocommit=True) as db,
        patch.object(tools, "lookup", read),
        patch.object(runner.Checkpoints, "save", publish),
        patch.object(runner.Checkpoints, "begin", intent),
        patch.object(store, "put", upload),
        patch.object(store, "get", verify),
        patch.object(pool, "call", send),
        pool,
    ):
        result = runner.run_once(pool, db, gateway, store)
        pipe.send(dict(counts, unexpected=result and result["outcome"]))


def contender(pool):
    fresh = copy(pool)
    fresh.args = list(pool.args)
    fresh.args[fresh.args.index("--slot") + 1] = str(uuid4())
    return fresh


def race(workers, threads, gateway, store, seed):
    barrier = Barrier(2)
    timings = {}
    reads, writes = [], []
    get, put = store.get, store.put

    def fetch(*args):
        data = get(*args)
        reads.append(len(data))
        return data

    def upload(key, data):
        put(key, data)
        writes.append(len(data))

    def compete(worker):
        slot, db = worker
        claim, call = slot.claim, slot.call

        def acquire():
            barrier.wait(timeout=15)
            start = timings.setdefault("requested_at", time.perf_counter())
            ticket = claim()
            if ticket:
                timings["claim_ms"] = round(1000 * (time.perf_counter() - start), 2)
                timings["pid"] = slot.proc.pid
            return ticket

        def trace(op, **kw):
            result = call(op, **kw)
            if op == "open":
                handle, info = result
                timings["launch_ms"] = round(info["launch_ns"] / 1e6, 2)
                timings["cid"] = info["cid"]
            if op == "read" and kw["path"] == WORK:
                assert base64.b64decode(result) == seed
                timings["file_bytes"] = len(seed)
            if op == "feedback":
                timings["reply"] = result["reply_id"]
            return result

        with patch.object(slot, "claim", acquire), patch.object(slot, "call", trace):
            return runner.run_once(slot, db, gateway, store)

    with patch.object(store, "get", fetch), patch.object(store, "put", upload):
        for scan in range(1, 9):
            winners = [r for r in threads.map(compete, workers) if r]
            if winners:
                (winner,) = winners
                timings["scans"] = scan
                break
            time.sleep(0.12)
        else:
            raise AssertionError("both slots remained idle")
    assert int(winner["epoch"]) == 2
    del timings["requested_at"]
    return winner, dict(timings, get_bytes=sum(reads), put_bytes=sum(writes))


def collect(admin, store, task, case):
    bucket = store.bucket

    def keys():
        return {
            r["Key"]
            for r in store.client.list_objects_v2(Bucket=bucket).get("Contents", [])
        }

    before = keys()
    pinned = {
        r[0]
        for r in admin.execute(
            "SELECT object_key FROM stored_object UNION SELECT manifest_key FROM checkpoint"
        )
    }
    expected = before - pinned
    assert len(expected) == (1 if case == "during" else 2)
    abandoned = {
        r[0] for r in admin.execute("SELECT object_key FROM checkpoint_upload")
    } - pinned
    assert len(abandoned) == 2 and expected <= abandoned
    assert all(f"/{task}/1/root/2/" in key for key in abandoned)
    assert not store.sweep(admin)
    admin.execute(
        "UPDATE checkpoint_upload SET expires_at=clock_timestamp()-interval '1 s'"
    )
    removed = set(store.sweep(admin))
    assert removed == abandoned and keys() == pinned and not store.sweep(admin)
    emit(
        "collected",
        scenario=case,
        reservations=len(removed),
        orphans=len(expected),
        pinned=len(pinned),
    )


def run(mode, cases, baseline=False):
    assert __debug__ and mode in ("controlled", "live")
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    official = mode == "live" and deepseek_file() is not None
    profile = "deepseek" if official else mode
    first = posts() if profile == "live" else 0
    observed = 0
    codes = {key: str(secrets.randbelow(90000000) + 10000000) for key in ("A", "B")}
    record = {"short": codes["A"], "details": codes["B"] + " " + sample(profile)[1]}
    emit("revision", head=version, mode=mode, baseline=baseline, cases=cases)
    with (
        lab(mode, tools=[(TOOL, record)], lease=15) as fixture,
        ExitStack() as stack,
        ThreadPoolExecutor(2) as threads,
    ):
        admin, db, pool, gateway, store, expert, server, base, accounts, services = (
            fixture
        )
        if server:
            server.scenario = "ok"
            stack.enter_context(patch.object(Handler, "reply", reply))
        api = stack.enter_context(
            httpx.Client(
                base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
            )
        )
        api.post("auth/login", json=accounts["owner"]).raise_for_status()
        pair = [contender(pool) for _ in range(2)]
        workers = [
            (
                stack.enter_context(slot),
                stack.enter_context(
                    psycopg.connect(
                        db.info.dsn, password=db.info.password, autocommit=True
                    )
                ),
            )
            for slot in pair
        ]
        assert workers[0][0].holder != workers[1][0].holder
        route, secret = next(iter(gateway.broker._routes.values()))

        def submit(text, conversation=None):
            body = dict(
                command="submit",
                resource_id=str(expert.resource_id),
                version=expert.version,
                message=text,
                conversation_id=conversation,
            )
            root = (
                api.post("tasks", json=body, headers={"Idempotency-Key": uuid4().hex})
                .raise_for_status()
                .json()["root_id"]
            )
            return "tasks/" + root

        def view(path):
            return api.get(path).raise_for_status().json()

        for index, case in enumerate(cases):
            conversation = None
            summary = case in ("B", "summary")
            if summary:
                path = submit(history_question(profile))
                history_calls = []
                gateway.audit = lambda *event: history_calls.append(event)
                assert runner.run_once(*workers[0], gateway, store)["outcome"] == "done"
                observed += sum(event[0] == "post" for event in history_calls)
                conversation = view(path)["conversation_id"]
            code = codes["B" if summary else "A"]
            seed = secrets.token_bytes(256)
            path = submit(question("details" if summary else "short"), conversation)
            task = int(view(path)["task"]["task_id"])
            receive, send = multiprocessing.Pipe(duplex=False)
            child = multiprocessing.Process(
                target=crash,
                args=(
                    send,
                    pool,
                    db.info.dsn,
                    db.info.password,
                    route,
                    secret,
                    seed,
                    STOPS[case],
                ),
            )
            child.start()
            send.close()
            child.join(140)
            if child.is_alive():
                child.kill()
                child.join()
            original = receive.recv() if receive.poll() else {}
            receive.close()
            emit("interruption", index=index, exit=child.exitcode, **original)
            assert child.exitcode == 71 and original["feedback"] == int(
                case in ("summary", "intent")
            )
            lab_env.until(lambda: original["cid"] not in lab_env.boxes(), 35)
            if case == "revoked":
                admin.execute("UPDATE preset_tool SET revoked_at=clock_timestamp()")
            if case == "outage":
                assert index == len(cases) - 1
                obj = services[1]
                label = storage["docker"](
                    "inspect", "--format", '{{index .Config.Labels "aet.p112"}}', obj
                )
                assert label == store.bucket and store.bucket.startswith("p112-")
                storage["docker"]("stop", "-t", "2", obj)
            if case in ("missing", "corrupt"):
                (key,) = admin.execute(
                    "SELECT object_key FROM object_ref WHERE task_id=%s AND step_no=2 AND logical_name='state'",
                    (task,),
                ).fetchone()
                if case == "missing":
                    store.client.delete_object(Bucket=store.bucket, Key=key)
                else:
                    response = store.client.get_object(Bucket=store.bucket, Key=key)
                    with response["Body"] as stream:
                        body = stream.read()
                    store.client.put_object(
                        Bucket=store.bucket, Key=key, Body=body[:-1] + b"?"
                    )
            due = admin.execute(
                "SELECT extract(epoch FROM due-clock_timestamp()) FROM task WHERE task_id=%s",
                (task,),
            ).fetchone()[0]
            time.sleep(max(0, float(due)) + 0.05)
            lab_env.until(
                lambda: admin.execute(
                    "SELECT due<=clock_timestamp() FROM task WHERE task_id=%s", (task,)
                ).fetchone()[0],
                30,
            )
            probe = Probe(admin, store)
            with ExitStack() as spies:
                probe.attach(spies, gateway)
                winner, metrics = race(workers, threads, gateway, store, seed)
            snap = view(path)
            events = admin.execute(
                "SELECT kind,lease_epoch,occurred_at FROM event WHERE task_id=%s ORDER BY event_id",
                (task,),
            ).fetchall()
            (claimed,) = [
                t for kind, epoch, t in events if kind == "task.claimed" and epoch == 2
            ]
            progress = [
                t
                for kind, epoch, t in events
                if kind == "step.completed" and epoch == 2
            ]
            elapsed = (
                round((progress[0] - claimed).total_seconds() * 1000, 2)
                if progress
                else None
            )
            ledger = admin.execute(
                "SELECT request_no,step_no,purpose,outcome,request_id FROM model_call WHERE task_id=%s ORDER BY request_no",
                (task,),
            ).fetchall()
            steps = admin.execute(
                "SELECT step_no,lease_epoch FROM checkpoint WHERE task_id=%s ORDER BY step_no",
                (task,),
            ).fetchall()
            receipts = admin.execute(
                "SELECT reply_id,call_id,consumed_by FROM tool_call WHERE task_id=%s",
                (task,),
            ).fetchall()
            queries = original["queries"] + len(probe.queries)
            post_count = original["posts"] + len(probe.posts)
            emit(
                "recovery",
                index=index,
                scenario=case,
                result=winner["outcome"],
                queries=queries,
                posts=post_count,
                steps=steps,
                ledger=[row[:4] for row in ledger],
                events=[(k, e) for k, e, _ in events],
                claim_to_step_ms=elapsed,
                answer_matches=bool(snap["answer"] and code in snap["answer"]),
                **{k: v for k, v in metrics.items() if k != "reply"},
            )
            observed += post_count
            assert post_count == len(ledger)
            if case in ("sending", "completed"):
                assert queries == 0 and len(ledger) == 1 and ledger[0][3] == case
                assert (
                    winner["outcome"] == "model_unknown" and not steps and not receipts
                )
                assert not snap["answer"] and not probe.posts
                continue
            assert queries == 1
            if case in ("during", "uncommitted"):
                assert steps == [(1, 1)] and not progress and not snap["answer"]
                assert winner["outcome"] == "tool_unknown" and len(ledger) == 1
                assert not probe.queries and not probe.posts and not probe.feedback
                assert not any(k == "tool.finished" for k, _, _ in events)
                collect(admin, store, task, case)
                continue
            if case in ("revoked", "missing", "corrupt", "outage"):
                assert winner["outcome"] == (
                    "tool_denied" if case == "revoked" else "storage_unavailable"
                )
                assert steps == [(1, 1), (2, 1)] and len(ledger) == 1
                assert (
                    not snap["answer"]
                    and not probe.posts
                    and not probe.queries
                    and not probe.feedback
                )
                continue
            (receipt,) = receipts
            assert metrics["cid"] != original["cid"]
            if baseline:
                assert winner["outcome"] == "model_unknown" and not progress
                assert len(ledger) == 1 and not snap["answer"]
                continue
            purposes = (
                ["initial", "continuation"]
                if not summary
                else ["initial", "summary", "continuation"]
            )
            assert [row[2] for row in ledger] == purposes and all(
                r[3] == "completed" for r in ledger
            )
            sealed = STOPS[case] if case != "intent" else 2
            assert steps == [
                (n, 1 if n <= sealed else 2) for n in range(1, len(purposes) + 2)
            ]
            assert admin.execute(
                "SELECT used FROM execution_budget WHERE task_id=%s", (task,)
            ).fetchone()[0] == len(steps)
            objects = admin.execute(
                """SELECT r.step_no,o.object_key,encode(o.sha256,'hex'),o.bytes
               FROM object_ref r JOIN stored_object o USING(scope_id,task_id,object_key)
               WHERE r.task_id=%s AND r.logical_name=%s ORDER BY r.step_no""",
                (task, "work/" + WORK),
            ).fetchall()
            assert (
                len(objects) == len(steps) and len({k for _, k, _, _ in objects}) == 1
            )
            assert store.get(*objects[-1][1:]) == seed
            assert winner["outcome"] == "done" and snap["answer"].count(code) == 1
            assert sum(k == "task.done" for k, _, _ in events) == 1
            assert metrics["file_bytes"] == len(seed) and metrics["reply"] == receipt[0]
            final = probe.posts[-1][1]["messages"]
            assert (
                final[-2]["tool_calls"][0]["id"]
                == final[-1]["tool_call_id"]
                == receipt[1]
            )
            assert code in final[-1]["content"] and receipt[2] == ledger[-1][4]
            assert len(probe.feedback) == 1 and len(probe.queries) == int(
                case == "pending"
            )
            assert admin.execute(
                "SELECT final_request_id FROM expert_output WHERE task_id=%s AND final_request_id IS NOT NULL",
                (task,),
            ).fetchall() == [(ledger[-1][4],)]
        total = admin.execute("SELECT count(*) FROM model_call").fetchone()[0]
        if official:
            assert total == observed
            emit(
                "PASS",
                cases=cases,
                gateway_posts=observed,
                ledger=total,
                baseline=baseline,
            )
            return
        peer = len(server.book) if server else posts() - first
        assert total == peer
        emit("PASS", cases=cases, peer=peer, ledger=total, baseline=baseline)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["controlled", "live"])
    parser.add_argument("cases", nargs="+", choices=STOPS)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    run(args.mode, args.cases, args.baseline)

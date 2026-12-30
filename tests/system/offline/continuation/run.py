"""X51. Resume one committed query on independent PostgreSQL and RustFS instances."""

import multiprocessing
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-15/c"), str(ROOT / "tests/P1-13")]
import lab13
import onsite_c as exercise

from app.checkpoints import Blocked, Store
from app.runner.pool import Pool
from ops.production.snapshot import inventory

storage = exercise.storage
emit = exercise.emit


@contextmanager
def client(url, owner):
    with httpx.Client(
        base_url=url, headers={"X-Requested-With": "aet-web"}, trust_env=False
    ) as api:
        api.post("auth/login", json=owner).raise_for_status()
        yield api


def interrupt(pool, db, gateway, seed):
    route, secret = next(iter(gateway.broker._routes.values()))
    receive, send = multiprocessing.Pipe(duplex=False)
    child = multiprocessing.Process(
        target=exercise.crash,
        args=(send, pool, db.info.dsn, db.info.password, route, secret, seed, 2),
    )
    child.start()
    send.close()
    child.join(140)
    if child.is_alive():
        child.kill()
        child.join()
    with receive:
        report = receive.recv() if receive.poll() else {}
    emit("interruption", exit=child.exitcode, **report)
    assert child.exitcode == 71 and report["queries"] == report["posts"] == 1
    assert report["feedback"] == 0
    exercise.lab_env.until(lambda: report["cid"] not in exercise.lab_env.boxes(), 35)
    return report


def capture(db, store, container):
    # _shutdown destroys its container before unregistering the executor.
    exercise.lab_env.until(
        lambda: not db.execute("SELECT 1 FROM executor").fetchone(), 35
    )
    start = time.perf_counter()
    with db.transaction():
        data = inventory(db, store)
        snapshot = db.execute("SELECT pg_export_snapshot()").fetchone()[0]
        dump = subprocess.check_output(
            [
                "docker",
                "exec",
                container,
                "pg_dump",
                "-Fc",
                "--snapshot",
                snapshot,
                "-U",
                "postgres",
                "postgres",
            ]
        )
    assert data["schema"] == len(list((ROOT / "db/migrations").glob("*.sql")))
    assert data["tables"]["checkpoint"][0] == 2
    objects = {}
    for page in store.client.get_paginator("list_objects_v2").paginate(
        Bucket=store.bucket
    ):
        for item in page.get("Contents", []):
            key = item["Key"]
            with store.client.get_object(Bucket=store.bucket, Key=key)[
                "Body"
            ] as stream:
                objects[key] = stream.read()
    assert (
        len(objects) == data["objects"]
        and sum(map(len, objects.values())) == data["bytes"]
    )
    emit(
        "backup",
        schema=data["schema"],
        tables=len(data["tables"]),
        dump_bytes=len(dump),
        objects=len(objects),
        bytes=data["bytes"],
        index=data["object_index"],
        elapsed_ms=round(1000 * (time.perf_counter() - start), 2),
    )
    return dump, objects, data


def restore(db, container, store, pair):
    dump, objects, expected = pair
    start = time.perf_counter()
    assert not db.execute("SELECT to_regclass('public.task')").fetchone()[0]
    assert not store.client.list_objects_v2(Bucket=store.bucket)["KeyCount"]
    roles = {}
    for role in ("aet_identity", "aet_tasks", "aet_scheduler", "aet_runner"):
        password = secrets.token_hex(24)
        db.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        roles[role] = make_conninfo(db.info.dsn, user=role, password=password)
    db.execute("GRANT aet_scheduler TO aet_runner")
    subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            container,
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "-U",
            "postgres",
            "-d",
            "postgres",
        ],
        input=dump,
        check=True,
    )
    missing = db.execute("""
        SELECT object_key FROM object_ref WHERE logical_name='state' AND step_no=2
    """).fetchone()[0]
    for key, body in objects.items():
        if key != missing:
            store.put(key, body)
    try:
        with db.transaction():
            inventory(db, store)
        raise AssertionError("paired inventory accepted a missing state object")
    except Blocked as exc:
        assert "missing" in str(exc), str(exc)
    store.put(missing, objects[missing])
    with db.transaction():
        actual = inventory(db, store)
    assert actual == expected, [
        (k, v[0], actual["tables"].get(k, [None])[0])
        for k, v in expected["tables"].items()
        if actual["tables"].get(k) != v
    ]
    emit(
        "restore",
        elapsed_ms=round(1000 * (time.perf_counter() - start), 2),
        missing_rejected=True,
        tables=len(actual["tables"]),
        index=actual["object_index"],
    )
    return roles


def resume(roles, admin, store, gateway, owner, path, seed, old, code, peer):
    env = exercise.lab_env
    image = (lab13.ROOT / "deploy/runner/offline/runner-amd64.id").read_text().strip()
    with (
        env.live.control(roles["aet_identity"], roles["aet_tasks"], emit) as url,
        client(url, owner) as api,
        env.scheduler(roles["aet_scheduler"], 15, 15) as login,
        ExitStack() as stack,
        ThreadPoolExecutor(2) as threads,
    ):
        workers = []
        for _ in range(2):
            slot = Pool(
                *login[:2],
                pool=env.POOL,
                slot=uuid4(),
                context="desktop-linux",
                arch="amd64",
                image=image,
            )
            try:
                stack.enter_context(slot)
            except RuntimeError:
                emit(
                    "registration_failed",
                    reason=getattr(slot, "hello", {}).get("reason"),
                )
                raise
            worker = psycopg.connect(roles["aet_runner"], autocommit=True)
            workers.append((slot, stack.enter_context(worker)))
        assert workers[0][0].holder != workers[1][0].holder
        env.until(
            lambda: admin.execute("SELECT due<=clock_timestamp() FROM task").fetchone()[
                0
            ],
            30,
        )
        probe = exercise.Probe(admin, store)
        with ExitStack() as spies:
            probe.attach(spies, gateway)
            winner, metrics = exercise.race(workers, threads, gateway, store, seed)
        assert winner["outcome"] == "done" and metrics["cid"] != old["cid"]
        assert metrics["file_bytes"] == len(seed)
        assert not probe.queries and len(probe.feedback) == len(probe.posts) == 1
        assert len(peer.book) == 2
        snapshot = api.get(path).raise_for_status().json()
        assert snapshot["answer"] == code and snapshot["state"] == "done"
        steps = admin.execute(
            "SELECT step_no,lease_epoch FROM checkpoint ORDER BY step_no"
        ).fetchall()
        assert steps == [(1, 1), (2, 1), (3, 2)]
        ledger = admin.execute("""
            SELECT request_id,purpose,outcome FROM model_call ORDER BY request_no
        """).fetchall()
        assert [row[1:] for row in ledger] == [
            ("initial", "completed"),
            ("continuation", "completed"),
        ]
        assert [str(row[0]) for row in ledger] == [row[0] for row in peer.book]
        (receipt,) = admin.execute(
            "SELECT reply_id,call_id,consumed_by FROM tool_call"
        ).fetchall()
        final = probe.posts[0][1]["messages"]
        assert (
            final[-2]["tool_calls"][0]["id"] == final[-1]["tool_call_id"] == receipt[1]
        )
        assert (
            code in final[-1]["content"]
            and metrics["reply"] == receipt[0]
            and receipt[2] == ledger[1][0]
        )
        assert admin.execute(
            "SELECT final_request_id FROM expert_output WHERE final_request_id IS NOT NULL"
        ).fetchall() == [(ledger[1][0],)]
        finals = admin.execute(
            "SELECT count(*) FROM event WHERE kind='task.done'"
        ).fetchone()[0]
        assert finals == 1
        (elapsed,) = admin.execute("""
            SELECT extract(epoch FROM (min(occurred_at) FILTER(WHERE kind='step.completed') -
                min(occurred_at) FILTER(WHERE kind='task.claimed')))*1000 FROM event WHERE lease_epoch=2
        """).fetchone()
        emit(
            "X51-resumed",
            steps=steps,
            model_posts=len(peer.book),
            tool_calls=old["queries"] + len(probe.queries),
            repeated_tool_calls=len(probe.queries),
            feedback=len(probe.feedback),
            result_sha256=sha256(snapshot["answer"].encode()).hexdigest(),
            answer_matches=snapshot["answer"] == code,
            finals=finals,
            claim_to_step_ms=round(float(elapsed), 2),
            **{k: v for k, v in metrics.items() if k != "reply"},
        )


def run():
    code = str(secrets.randbelow(90000000) + 10000000)
    seed = secrets.token_bytes(256)
    record = {"short": code, "details": "unused"}
    with (
        exercise.lab(
            "controlled", tools=[(exercise.TOOL, record)], lease=15
        ) as fixture,
        patch.object(exercise.Handler, "reply", exercise.reply),
    ):
        admin, db, pool, gateway, store, expert, peer, url, accounts, services = fixture
        peer.scenario = "ok"
        with exercise.contender(pool), client(url, accounts["owner"]) as api:
            task = (
                api.post(
                    "tasks",
                    headers={"Idempotency-Key": uuid4().hex},
                    json={
                        "command": "submit",
                        "resource_id": str(expert.resource_id),
                        "version": expert.version,
                        "message": exercise.question("short"),
                    },
                )
                .raise_for_status()
                .json()
            )
        path = "tasks/" + task["root_id"]
        old = interrupt(pool, db, gateway, seed)
        assert len(peer.book) == 1
        pair = capture(admin, store, services[0])
        with (
            patch.dict(os.environ),
            storage["cluster"]() as fresh,
            storage["db"]() as restored,
        ):
            replacement = Store(storage["client"](), os.environ["TEST_P112_BUCKET"])
            assert (
                not set(services).intersection(fresh)
                and replacement.bucket != store.bucket
            )
            roles = restore(restored, fresh[0], replacement, pair)
            resume(
                roles,
                restored,
                replacement,
                gateway,
                accounts["owner"],
                path,
                seed,
                old,
                code,
                peer,
            )
        with admin.transaction():
            assert inventory(admin, store) == pair[2]
        emit("PASS", source_unchanged=True)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions required")
    lab13.ROOT = Path(os.getenv("AET_P6_SOURCE", ROOT))
    storage["docker"]("image", "inspect", "--format", "{{.Id}}", storage["PG"])
    if "--baseline" in sys.argv:
        exercise.run("controlled", ["A"])
    else:
        run()

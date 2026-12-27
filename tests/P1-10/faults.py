import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from statistics import median
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import httpx
from isolation import FILE, background, bound, encoded, gone, open_box, record
from lab_env import (
    ARCH,
    ENV,
    OUT,
    POOL,
    ROOT,
    Actor,
    boxes,
    cli,
    docker,
    emit,
    healthy,
    inventory,
    live,
    reap,
    scheduler,
    terminal,
    until,
)

from app.worker import Worker


def takeover(db, service, user):
    with (
        scheduler(service, 16 if ARCH == "arm64" else 6, 25) as login,
        Actor(login) as old,
        Actor(login) as new,
    ):
        receipt = user.submit("expired")
        root = receipt["root_id"]
        token = bound(db, old, receipt)
        h, r = open_box(old, token)
        cid = r["cid"]
        payload = b"one-step".ljust(65536, b".")
        pin = record(old, h, payload)
        old.call("write", handle=h, path="private", data="eA==")
        background(cid)
        before = live.lease(db, root)
        old.call("renew", ticket=token)
        renewed = live.lease(db, root)
        assert renewed["due"] > before["due"] and renewed["epoch"] == 1
        assert new.call("claim") is None
        until(lambda: not live.lease(db, root)["valid_time"], 30)
        process = gone(cid)
        expired = live.lease(db, root)
        assert (
            expired["due"] == renewed["due"] and expired["events"] == renewed["events"]
        )
        emit(
            "lease_expired",
            old=cid,
            before=before,
            renewed=renewed,
            after=expired,
            process=process,
        )
        new_ticket = bound(db, new, receipt)
        assert new_ticket["offer"]["message"] == token["offer"]["message"]
        assert (
            new_ticket["offer"]["lease_epoch"] == "2"
            and new_ticket["holder"] != token["holder"]
        )
        new_handle, report = open_box(new, new_ticket, pin=pin, data=encoded(payload))
        assert report["cid"] != cid and new_handle["owner"] == h["owner"]
        stale = [
            old.deny("open", ticket=token),
            old.deny("renew", ticket=token),
            old.deny("finish", handle=h),
            old.deny("read", handle=h, path=FILE),
            new.deny("release", handle=h),
            new.deny("write", handle=h, path=FILE, data="eA=="),
            new.deny("open", ticket=token),
        ]
        old.call("release", handle=h)
        old.call("release", handle=h)
        with ThreadPoolExecutor(2) as pool:
            sweeps = list(pool.map(lambda _: reap(), range(2)))
        assert all(r["removed"] == [] for r in sweeps)
        assert set(inventory("after-old-release")) == {report["cid"]}
        assert new.call("read", handle=new_handle, path=FILE) == encoded(payload)
        new.deny("read", handle=new_handle, path="private")
        assert new.call("finish", handle=new_handle)
        emit(
            "takeover",
            pin=pin,
            report=report,
            stale=stale,
            sweeps=sweeps,
            final=live.lease(db, root),
        )
        terminal(db, "takeover-finished")


def crash(db, service, user):
    health = 14 if ARCH == "arm64" else 6
    with scheduler(service, 60, health) as login, Actor(login) as actor:
        receipt = user.submit("crash")
        token = bound(db, actor, receipt)
        h, r = open_box(actor, token)
        cid = r["cid"]
        record(actor, h, b"crash fixture")
        background(cid)
        before = inventory("before-kill")
        assert set(before) == {cid} and before[cid]["state"] == "running"
        start = time.perf_counter_ns()
        actor.kill()
        immediate = inventory("post-kill")
        assert set(immediate) == {cid}
    until(lambda: boxes()[cid]["state"] == "exited")
    elapsed = (time.perf_counter_ns() - start) / 1e6
    state = json.loads(docker("inspect", "--format", "{{json .State}}", cid))
    assert not state["Running"] and state["Pid"] == 0
    row = live.lease(db, receipt["root_id"])
    assert row["valid_time"] and row["holder"] == actor.holder
    emit("orphan_stopped", cid=cid, state=state, elapsed_ms=elapsed, row=row)
    with scheduler(service, 60, health) as restarted:
        start = time.perf_counter_ns()
        with ThreadPoolExecutor(2) as pool:
            sweeps = list(pool.map(lambda _: reap(), range(2)))
        assert set().union(*(s["removed"] for s in sweeps)) == {cid}
        assert not inventory("restart-sweep")
        emit(
            "concurrent_reap",
            cid=cid,
            sweeps=sweeps,
            ms=(time.perf_counter_ns() - start) / 1e6,
            process=gone(cid),
        )
        until(lambda: healthy(db) == 0, 25)

        def counts():
            return db.execute("""SELECT (SELECT count(*) FROM task),(SELECT count(*) FROM event),
             (SELECT count(*) FROM outbox),(SELECT count(*) FROM operation)""").fetchone()

        pre = counts()
        user.submit("pool-lost", 503)
        assert user.submit("crash") == receipt
        assert counts() == pre and not boxes()
        user.cancel(receipt)
        emit(
            "offline",
            healthy=healthy(db),
            counts=pre,
            row=live.lease(db, receipt["root_id"]),
        )
        with Actor(restarted, actor.slot) as next_actor:
            receipt2 = user.submit("after-restart")
            ticket = bound(db, next_actor, receipt2)
            fresh, report = open_box(next_actor, ticket)
            assert fresh["holder"] != actor.holder and report["cid"] != cid
            next_actor.deny("release", handle=h)
            assert reap() == {"removed": []}
            assert next_actor.call("shell", handle=fresh, command="pwd") == "/work"
            emit(
                "physical_slot_reused",
                slot=actor.slot,
                old=cid,
                new=report["cid"],
                handle=fresh,
            )
            assert next_actor.call("finish", handle=fresh)
        terminal(db, "crash-finished")


def scheduler_loss(db, service, user):
    with ExitStack() as stack:
        with scheduler(service, 60, 20) as login:
            actor = stack.enter_context(Actor(login))
            receipt = user.submit("lost-scheduler")
            ticket = bound(db, actor, receipt)
            _h, r = open_box(actor, ticket)
            background(r["cid"])
        assert actor.proc.wait(timeout=18) == 1
        process = gone(r["cid"])
        row = live.lease(db, receipt["root_id"])
        assert row["valid_time"] and row["state"] == "running"
        user.cancel(receipt)
        emit(
            "scheduler_unreachable",
            cid=r["cid"],
            process=process,
            row=row,
            pool_exit=actor.proc.returncode,
        )
    with scheduler(service, 30, 20):
        until(
            lambda: (
                not db.execute(
                    "SELECT count(*) FROM outbox WHERE consumed_at IS NULL"
                ).fetchone()[0]
            )
        )
        terminal(db, "lost-scheduler")


def gate(db, login, user):
    url, key, _ = login
    slot = str(uuid4())
    info = json.loads(
        subprocess.check_output(cli("check", slot), cwd=ROOT, env=ENV, timeout=40)
    )
    emit("gate_ready", slot=slot, info=info)
    with Worker(
        url, key, isolation="sandbox", pool_id=UUID(POOL), slot_id=UUID(slot)
    ) as worker:
        receipt = user.submit("before-start")
        token = worker.claim(worker.offer())
        assert token and worker.check(token) is None
        assert worker.start(token)
        samples = []
        for _ in range(12):
            start = time.perf_counter_ns()
            assert worker.check(token)
            samples.append((time.perf_counter_ns() - start) / 1e6)
        emit("check_cost", ms=samples, median_ms=median(samples))
        assert worker.retire()
        try:
            worker.check(token)
            raise AssertionError("retired token still accepted")
        except httpx.HTTPStatusError as exc:
            assert exc.response.status_code == 401
        user.cancel(receipt)
        emit(
            "start_required",
            ticket=token.model_dump(mode="json"),
            before=None,
            after=True,
            retired=401,
        )


def runtime_loss(db, service, user):
    context = "p110-" + uuid4().hex
    endpoint = docker(
        "context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}"
    )
    assert endpoint.startswith("npipe:")
    with TemporaryDirectory(dir=OUT) as config, scheduler(service, 60, 15) as login:

        def configure(operation, host):
            subprocess.run(
                [
                    "docker",
                    "--config",
                    config,
                    "context",
                    operation,
                    context,
                    "--docker",
                    "host=" + host,
                ],
                env=ENV,
                check=True,
                timeout=10,
                stdout=subprocess.DEVNULL,
            )

        configure("create", endpoint)
        with Actor(login, context=context, config=config) as actor:
            receipt = user.submit("runtime-off")
            ticket = bound(db, actor, receipt)
            _h, r = open_box(actor, ticket)
            cid = r["cid"]
            background(cid)
            configure("update", "npipe:////./pipe/" + context + "-absent")
            until(lambda: healthy(db) == 0)
            assert actor.proc.wait(timeout=15) == 1
            user.submit("runtime-no-admission", 503)
            until(lambda: boxes()[cid]["state"] == "exited")
            row = live.lease(db, receipt["root_id"])
            assert row["valid_time"]
            orphan = inventory("runtime-unknown")
            configure("update", endpoint)
            result = reap()
            assert result["removed"] == [cid]
            emit(
                "runtime_lost",
                pool_exit=actor.proc.returncode,
                cid=cid,
                orphan=orphan,
                healthy=healthy(db),
                row=row,
                reaped=result,
                process=gone(cid),
            )
            user.cancel(receipt)
        terminal(db, "runtime-recovered")


def watchdog():
    from app.sandbox.runtime import Runtime

    runtime = Runtime(
        UUID(POOL), uuid4(), context="desktop-linux", arch=ARCH, emulate=ARCH == "arm64"
    )
    runtime.preflight()
    box = runtime.launch(uuid4(), 1, uuid4(), "1")
    try:
        background(box.cid)
        assert box.exchange({"op": "ping", "ttl": 1.0}) == {"ok": True}
        start = time.perf_counter_ns()
        until(lambda: not box.alive())
        stopped = json.loads(docker("inspect", "--format", "{{json .State}}", box.cid))
        assert (
            not stopped["Running"]
            and stopped["Pid"] == 0
            and stopped["ExitCode"] == 124
        )
        emit(
            "watchdog",
            cid=box.cid,
            elapsed_ms=(time.perf_counter_ns() - start) / 1e6,
            after=stopped,
        )
    finally:
        box.close()
        box.close()
    assert not inventory("watchdog")

import base64
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from uuid import uuid4

import httpx
from lab_env import (
    ARCH,
    DENIED,
    DOCKER,
    ENV,
    POOL,
    ROOT,
    Actor,
    boxes,
    cli,
    digest,
    docker,
    emit,
    healthy,
    inventory,
    line,
    live,
    terminal,
    until,
)

from app.worker import Worker

FILE = "same/report"


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def bound(db, actor, receipt):
    ticket = actor.call("claim")
    msg = ticket["offer"]["message"]
    assert msg["root_id"] == receipt["root_id"] and ticket["holder"] == actor.holder
    row = live.lease(db, receipt["root_id"])
    assert row["valid_time"] and row["events"][-1] == "task.started"
    assert (
        row["holder"] == actor.holder
        and str(row["epoch"]) == ticket["offer"]["lease_epoch"]
    )
    emit("bound", ticket=ticket, pid=actor.pid, row=row)
    return ticket


def open_box(actor, ticket, **kw):
    handle, report = actor.call("open", ticket=ticket, **kw)
    assert (
        handle["holder"] == actor.holder
        and handle["epoch"] == ticket["offer"]["lease_epoch"]
    )
    assert handle["owner"]["task_id"] == ticket["offer"]["message"]["task_id"]
    assert report["ready"]["machine"] == {"amd64": "x86_64", "arm64": "aarch64"}[ARCH]
    return handle, report


def record(actor, handle, payload):
    result = actor.call("write", handle=handle, path=FILE, data=encoded(payload))
    assert result["bytes"] == len(payload) and result["sha256"] == digest(payload)
    assert actor.call("read", handle=handle, path=FILE) == encoded(payload)
    return {
        "owner": handle["owner"],
        "step": 1,
        "path": FILE,
        "sha256": digest(payload),
        "size": len(payload),
    }


def background(cid):
    docker(
        "exec", "-d", cid, "/bin/sh", "-c", "trap '' TERM; while :; do sleep 3; done"
    )
    processes = until(
        lambda: (
            p
            if len((p := docker("top", cid, "-eo", "pid,ppid,comm")).splitlines()) >= 4
            else None
        )
    )
    assert "sh" in processes and "sleep" in processes
    emit("background", cid=cid, processes=processes)


def gone(cid):
    until(lambda: cid not in boxes())
    state = live.dead(cid)
    processes = subprocess.run(
        [*DOCKER, "top", cid], check=False, capture_output=True, timeout=8
    )
    assert processes.returncode and b"No such container" in processes.stderr
    return {"read": state, "top": processes.stderr.decode().strip()}


def denial_inputs(actor, handle, cid, ticket):
    mount = actor.deny(
        "open", ticket=ticket, mounts=[{"source": "/", "target": "/work"}]
    )
    docker(
        "exec",
        cid,
        "sh",
        "-ec",
        "mkdir /tmp/other; echo safe > /tmp/other/value; ln -s /tmp/other link; ln -s /tmp/other/value leaf; echo original > keep; ln keep hard; mkfifo pipe",
    )
    paths = [
        "",
        "/etc/passwd",
        "../tmp/other/value",
        "same/../../tmp",
        "./file",
        "same//value",
        "same/",
        "a\\b",
        "C:/Windows",
        "p\0q",
        "a/" * 16 + "b",
        "a" * 257,
        "link/value",
        "leaf",
        "hard",
        "pipe",
        ".",
        "/proc/1/root/etc/hosts",
    ]
    rejected = {}
    for path in paths:
        rejected[path] = [
            actor.deny("read", handle=handle, path=path),
            actor.deny("write", handle=handle, path=path, data="eA=="),
            actor.deny("shell", handle=handle, command="sha256", path=path),
        ]
    assert docker("exec", cid, "cat", "/tmp/other/value", "keep") == "safe\noriginal"
    owner = handle["owner"]
    fields = {}
    for k, v in owner.items():
        changed = {
            **owner,
            k: v + 1
            if isinstance(v, int)
            else "99" + v
            if k != "dispatch_sha256"
            else "0" * 64,
        }
        fields[k] = actor.deny("read", handle={**handle, "owner": changed}, path=FILE)
    for key in ("holder", "allocation", "epoch"):
        fields[key] = actor.deny(
            "release", handle={**handle, key: "777" if key == "epoch" else str(uuid4())}
        )
    commands = ["sh", "pwd;id", "$(id)", "env", "mount", "curl", "sleep", "cat"]
    for command in commands:
        actor.deny("shell", handle=handle, command=command)
    actor.deny(
        "write", handle=handle, path="too-big", data=encoded(b"x" * (256 * 1024 + 1))
    )
    actor.deny("shell", handle=handle, command="pwd", env={"PATH": "/tmp"})
    oversize = actor.deny("read", handle=handle, path="x" * 361000)
    assert actor.call("shell", handle=handle, command="pwd") == "/work"
    emit(
        "path_and_owner",
        cid=cid,
        mount=mount,
        path_read_write_shell=rejected,
        changed_fields=fields,
        denied_commands=commands,
        unchanged=["safe", "original"],
        too_large="denied",
        env_override="denied",
        path_361000=oversize,
    )


def dial(cid, address):
    result = subprocess.run(
        [
            *DOCKER,
            "exec",
            cid,
            "/bin/bash",
            "-c",
            'exec 3<>"/dev/tcp/$1/8123"',
            "dial",
            address,
        ],
        check=False,
        capture_output=True,
        timeout=12,
    )
    emit(
        "egress",
        cid=cid,
        endpoint=address,
        code=result.returncode,
        stderr=result.stderr.decode().strip(),
    )
    assert (
        result.returncode
        and b"Network is unreachable" in result.stderr
        and not result.stdout
    )


def protocol(db, login, a):
    url, key, probe = login
    with httpx.Client(base_url=url, trust_env=False) as client:
        for secret, isolation in ((probe, "sandbox"), (key, "probe")):
            r = client.post(
                "/hello",
                json={
                    "v": 1,
                    "capability": "direct",
                    "isolation": isolation,
                    **(
                        {"pool_id": POOL, "slot_id": str(uuid4())}
                        if isolation == "sandbox"
                        else {}
                    ),
                },
                headers={"Authorization": "Bearer " + secret},
            )
            assert r.status_code == 401
            emit("wrong_credential", isolation=isolation, status=r.status_code)
    assert healthy(db) == 0
    with Worker(url, probe) as w:
        a.submit("probe-only", 503)
        assert w.offer() is None
        assert w.retire()
    for mode in ["absent", "arch"] if ARCH == "arm64" else ["absent"]:
        context = "missing-" + uuid4().hex if mode == "absent" else "desktop-linux"
        peer = Actor(login, context=context) if mode == "absent" else None
        if peer:
            proc = peer.proc
        else:
            proc = subprocess.Popen(
                cli("check", str(uuid4()), emulate=False),
                env=ENV,
                cwd=ROOT,
                stdout=subprocess.PIPE,
                text=True,
            )
        msg = line(proc)
        proc.communicate(timeout=10)
        assert (
            proc.returncode == 1
            and msg["error"] == "executor_unavailable"
            and healthy(db) == 0
        )
        emit(
            "runtime_unavailable",
            mode=mode,
            response=msg,
            code=proc.returncode,
            registered=healthy(db),
        )
    a.submit("unavailable", 503)
    assert not inventory("unavailable")


def matrix(db, login, a, b, address):
    with ExitStack() as stack, ThreadPoolExecutor(3) as pool:
        workers = list(pool.map(stack.enter_context, [Actor(login) for _ in range(3)]))
        assert len({w.pid for w in workers}) == healthy(db) == 3
        emit("readiness", reports=[w.hello for w in workers])
        duplicate = Actor(login, workers[0].slot)
        denied = line(duplicate.proc)
        duplicate.proc.communicate(timeout=8)
        assert (
            duplicate.proc.returncode == 1
            and denied["error"] == "executor_unavailable"
            and healthy(db) == 3
        )
        active = db.execute(
            "SELECT holder,pool_id,slot_id FROM executor WHERE pool_id=%s", (POOL,)
        ).fetchall()
        assert {str(row[2]) for row in active} == {w.slot for w in workers}
        emit("duplicate", slot=duplicate.slot, registered=active, rejected=denied)
        ra = a.submit("first")
        receipts = [
            ra,
            b.submit("second"),
            a.submit("third", conversation=ra["conversation_id"]),
        ]
        with Worker(login[0], login[2]) as other:
            assert other.offer() is None and other.retire()
        tickets = [bound(db, w, r) for w, r in zip(workers, receipts, strict=True)]
        opened = list(pool.map(open_box, workers, tickets))
        handles, reports = zip(*opened, strict=True)
        ids = [r["cid"] for r in reports]
        owners = [h["owner"] for h in handles]
        assert (
            owners[0]["conversation_id"]
            == owners[2]["conversation_id"]
            == ra["conversation_id"]
        )
        assert [o["principal_id"] for o in owners] == ["1", "2", "1"]
        assert len({o["instance_id"] for o in owners}) == 3
        emit("matrix", handles=handles, reports=reports)
        for key in ("pid", "net", "mnt", "ipc"):
            assert len({r["ready"]["namespaces"][key] for r in reports}) == 3
        rows = inventory("matrix")
        assert set(rows) == set(ids)
        for cid, h in zip(ids, handles, strict=True):
            assert all(rows[cid][k] == h[k] for k in ("holder", "allocation", "epoch"))
        marks = [uuid4().hex[:16] for _ in workers]
        payloads = [m.encode().ljust(65536, b".") for m in marks]
        pins = list(pool.map(record, workers, handles, payloads))
        for w, m, h in zip(workers, marks, handles, strict=True):
            w.call("write", handle=h, path="same/" + m, data=encoded(m.encode()))
        for i, (w, h, cid) in enumerate(zip(workers, handles, ids, strict=True)):
            env = w.call("shell", handle=h, command="instance")
            sha = w.call("shell", handle=h, command="sha256", path=FILE)
            assert env == owners[i]["instance_id"] and sha == pins[i]["sha256"]
            cross = []
            for j, foreign in enumerate(handles):
                if j == i:
                    continue
                checks = [
                    w.deny("read", handle=h, path="same/" + marks[j]),
                    w.deny("read", handle=foreign, path=FILE),
                    w.deny("shell", handle=foreign, command="instance"),
                    w.deny("write", handle=foreign, path=FILE, data=""),
                    w.deny("release", handle=foreign),
                ]
                cross.append([j, checks])
            process = docker(
                "exec", cid, "sh", "-ec", 'printf "%s " "$AET_INSTANCE"; ls same'
            )
            assert process.split() == [env, *sorted([marks[i], "report"])]
            emit(
                "isolation",
                index=i,
                env=env,
                sha256=sha,
                process=process,
                mark=marks[i],
                cross=cross,
            )
            dial(cid, address)
        x, y, z = workers
        hx, hy, hz = handles
        denial_inputs(x, hx, ids[0], tickets[0])
        background(ids[1])
        before = live.lease(db, receipts[1]["root_id"])
        start = time.perf_counter_ns()
        assert (
            db.execute("UPDATE membership SET enabled=false WHERE scope_id=2").rowcount
            == 1
        )
        invalid = live.lease(db, receipts[1]["root_id"])
        assert invalid["valid_time"] and not invalid["member"]
        until(lambda: ids[1] not in boxes())
        latency = (time.perf_counter_ns() - start) / 1e6
        after = live.lease(db, receipts[1]["root_id"])
        assert (
            after["valid_time"]
            and before["events"] == after["events"]
            and before["due"] == after["due"]
        )
        emit(
            "idle_revocation",
            before=before,
            invalid=invalid,
            after=after,
            absent_ms=latency,
            process=gone(ids[1]),
            read=y.deny("read", handle=hy, path=FILE),
            finish=y.deny("finish", handle=hy),
            renew=y.deny("renew", ticket=tickets[1]),
        )
        assert (
            db.execute("UPDATE membership SET enabled=true WHERE scope_id=2").rowcount
            == 1
        )
        y.deny("open", ticket=tickets[1])
        b.cancel(receipts[1])
        assert x.call("read", handle=hx, path=FILE) == encoded(payloads[0])
        assert z.call("read", handle=hz, path=FILE) == encoded(payloads[2])
        background(ids[0])
        a.cancel(ra)
        emit(
            "idle_cancel",
            row=live.lease(db, ra["root_id"]),
            process=gone(ids[0]),
            stale=x.deny("finish", handle=hx),
        )
        assert (
            z.call("shell", handle=hz, command="instance") == owners[2]["instance_id"]
        )
        z.call("release", handle=hz)
        z.call("release", handle=hz)
        assert not inventory("double-release")
        for pin, data in (
            (pins[0], payloads[0]),
            (pins[2], payloads[0]),
            (pins[2], payloads[2][:-1]),
        ):
            z.deny("open", ticket=tickets[2], pin=pin, data=encoded(data))
        assert not inventory("wrong-owner-digest-size")
        fresh, report = open_box(z, tickets[2], pin=pins[2], data=encoded(payloads[2]))
        assert report["cid"] != ids[2]
        z.call("release", handle=hz)
        z.deny("read", handle=hz, path=FILE)
        z.deny("read", handle=fresh, path="same/" + marks[2])
        assert z.call("read", handle=fresh, path=FILE) == encoded(payloads[2])
        emit(
            "same_ticket_rebuild",
            old=ids[2],
            new=report,
            handle=fresh,
            repeat_release="safe",
            pin=pins[2],
            foreign_corrupt_truncated=[DENIED] * 3,
        )
        assert z.call("finish", handle=fresh)
        terminal(db, "matrix-finished")

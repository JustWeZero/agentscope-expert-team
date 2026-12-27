"""Existing P1-08 HTTP API and P1-09 lease authority, only on an empty test cluster."""

import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from slot import ARCH, DOCKER, HERE, elapsed, remove

sys.path.insert(0, str(HERE.parent / "P1-09"))
dispatch = runpy.run_path(str(HERE.parent / "P1-09/run.py"))
fixture = dispatch["fixture"]


@contextmanager
def database(out, emit):
    # Give the P1-04 helper its own package, server log and data directory.
    native = dispatch["NATIVE"]
    with TemporaryDirectory(dir=out) as tmp:
        dest = Path(tmp)
        assert dest.resolve().parent == out.resolve()
        script = shutil.copy(native, dest)
        shutil.copytree(
            native.parent / ".runtime/package/native", dest / ".runtime/package/native"
        )
        with (
            runpy.run_path(str(script))["cluster"]() as cfg,
            psycopg.connect(**cfg, autocommit=True) as db,
        ):
            emit(
                "postgres",
                version=db.execute("select version()").fetchone(),
                port=cfg["port"],
                applied=fixture.migrate.migrate(db),
            )
            yield db, make_conninfo(**cfg)


@contextmanager
def control(auth, tasks, emit):
    env = {"SystemRoot": os.environ["SystemRoot"]}
    for name in ("AET_WEB_DIST", "AET_SESSION_COOKIE"):
        if name in os.environ:
            env[name] = os.environ[name]
    with subprocess.Popen(
        [sys.executable, "-I", "-u", str(HERE / "control.py")],
        cwd=HERE,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    ) as proc:
        print(json.dumps([auth, tasks]), file=proc.stdin, flush=True)
        pid, base = json.loads(proc.stdout.readline())
        emit("control", pid=pid, base=base)
        try:
            yield base
        finally:
            result = json.loads(proc.communicate("\n", timeout=15)[0])
            emit("control_exit", pid=pid, **result)
            assert proc.returncode == 0 and result["child_events"] == []


def request(client, emit, path, body=None, key=None, status=200):
    headers = {"Idempotency-Key": key} if key else {}
    r = client.request("POST" if body else "GET", path, json=body, headers=headers)
    result = r.json()
    emit(
        "http",
        path=path,
        key=key,
        expected=status,
        status=r.status_code,
        request=r.headers["x-request-id"],
        result=result
        if path != "auth/login"
        else {"workspace": result.get("workspace_id")},
    )
    assert r.status_code == status
    return result


def lease(db, root):
    return db.execute(
        """SELECT jsonb_build_object(
        'observed',clock_timestamp(),'holder',holder,'attempt',attempt_no,
        'epoch',lease_epoch,'due',due,'state',state,'valid_time',due>clock_timestamp(),
        'member',enabled,'scope',t.scope_id,'task',t.task_id,
        'events',(SELECT jsonb_agg(e.kind ORDER BY e.event_id) FROM event e
            WHERE e.scope_id=t.scope_id AND e.task_id=t.task_id AND e.attempt_no=t.attempt_no))
        FROM task t JOIN membership USING(scope_id) WHERE t.root_id=%s""",
        (root,),
    ).fetchone()[0]


def until(predicate, seconds=90):
    end = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < end
        time.sleep(0.1)


def dead(cid):
    p = subprocess.run(
        [*DOCKER, "exec", cid, "cat", "same/report"],
        capture_output=True,
        timeout=10,
        check=False,
    )
    err = p.stderr.decode().strip()
    assert p.returncode and not p.stdout and "No such container" in err
    return {"code": p.returncode, "stderr": err}


def gates(slot, crash, emit, inventory, out, run, address):
    with database(out, emit) as (db, dsn):
        accounts = fixture.seed(db, emit)
        auth = fixture.role(db, dsn, "aet_identity", "identity_grants.sql", emit)
        tasks = fixture.role(db, dsn, "aet_tasks", "task_grants.sql", emit)
        scheduler = dispatch["scheduler_role"](db, dsn, tasks, emit)
        db.execute("INSERT INTO queue_policy VALUES(1,1,true,12,6,'probe')")
        with (
            control(auth, tasks, emit) as base,
            dispatch["service"](
                scheduler, *((60, 25) if ARCH == "arm64" else (24, 9)), emit
            ) as login,
            httpx.Client(
                base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
            ) as a,
            httpx.Client(
                base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
            ) as b,
        ):
            for client, user in ((a, "owner"), (b, "member")):
                assert (
                    request(client, emit, "auth/login", accounts[user])["workspace_id"]
                    == "1"
                )

            def submit(client, key, status=200):
                body = {
                    "command": "submit",
                    "resource_id": "1" if client is a else "2",
                    "version": 1,
                    "message": "P1-02 " + key,
                }
                return request(client, emit, "tasks", body, key, status)

            def launch(w, client, key, marker):
                receipt = submit(client, key)
                ticket = w("claim")
                msg = ticket["offer"]["message"]
                root = receipt["root_id"]
                assert msg["root_id"] == root and msg["scope_id"] == (
                    "1" if client is a else "2"
                )
                box = w("boot", ticket)
                file = w("seed", ticket)
                processes = w("background", ticket)
                assert "sh" in processes and "sleep" in processes
                emit(
                    "bound",
                    key=key,
                    worker=w("hello"),
                    ticket=ticket,
                    container=box,
                    marker=marker,
                    written=file,
                    processes=processes,
                    row=lease(db, root),
                )
                return root, ticket, box["cid"], receipt

            def deny(w, ticket, cid, root, reason):
                pre = lease(db, root)
                assert pre["events"] == [
                    "task.submitted",
                    "task.transmitted",
                    "task.claimed",
                    "task.started",
                ]
                results = [
                    w(op, ticket)
                    for op in ("inspect", "seed", "save", "boot", "restore")
                ]
                finish = w("finish")
                after = lease(db, root)
                emit(
                    "invalidated",
                    reason=reason,
                    old=cid,
                    before=pre,
                    results=results,
                    finish=finish,
                    read_after_kill=dead(cid),
                    after=after,
                )
                assert all(r == {"denied": "lease", "renewed": False} for r in results)
                assert (
                    not finish
                    and pre["events"] == after["events"]
                    and pre["due"] == after["due"]
                )
                assert cid not in inventory(reason)[0]

            ma, mb = "a" * 16, "b" * 16
            with (
                slot("pool", {}, ma, login) as old,
                slot("pool", {}, mb, login) as revoked,
            ):
                ra, ta, ca, _ = launch(old, a, "expire", ma)
                rb, tb, cb, _ = launch(revoked, b, "revoke", mb)
                for w, own, other, mark, foreign in (
                    (old, ta, tb, ma, mb),
                    (revoked, tb, ta, mb, ma),
                ):
                    read = w("inspect", own, foreign)
                    denied = w("inspect", other)
                    emit(
                        "authenticated_read",
                        holder=own["holder"],
                        actual=read,
                        foreign=denied,
                    )
                    assert read["head"] == mark and read["shell"] == "/work:env-" + mark
                    assert denied == {"denied": "scope"} and all(
                        r[0] == 1 for r in read["reads"].values()
                    )
                assert (
                    db.execute(
                        "UPDATE membership SET enabled=false WHERE scope_id=2"
                    ).rowcount
                    == 1
                )
                revoked_row = lease(db, rb)
                assert not revoked_row["member"] and revoked_row["valid_time"]
                deny(revoked, tb, cb, rb, "revoked-member")
                assert old("inspect", ta, mb)["head"] == ma
                dial = old("dial", ta, address)
                assert dial["errno"] == 101 and not dial["reply"]
                saved = old("save", ta)
                pin = saved["sha256"]
                copy = out / "step1.json"
                copy.write_text(json.dumps(saved), encoding="ascii")
                emit(
                    "handoff",
                    owner=saved["owner"],
                    bytes=saved["bytes"],
                    sha256=pin,
                    dial=dial,
                )
                until(lambda: not lease(db, ra)["valid_time"])
                deny(old, ta, ca, ra, "expired")
                with slot("pool", {}, "c" * 16, login, pin) as new:
                    ticket = new("claim")
                    assert ticket["offer"]["message"] == ta["offer"]["message"]
                    assert (
                        ticket["offer"]["lease_epoch"] == "2"
                        and ticket["holder"] != ta["holder"]
                    )
                    fresh = new("restore", ticket, json.loads(copy.read_text("ascii")))
                    copy.unlink()
                    assert fresh["cid"] != ca
                    cross = new("inspect", ta)
                    view = fresh["progress"]
                    rejected = old("finish")
                    assert (
                        cross == {"denied": "scope"}
                        and view["head"] == ma
                        and view["step"] == 2
                        and view["sha256"] == pin
                        and view["bytes"] == 65536
                        and view["files"] == ["report"]
                        and view["tmp"] == []
                        and view["variable"] == "unset"
                        and not rejected
                    )
                    assert new("finish")
                    assert lease(db, ra)["events"].count("task.done") == 1
                    emit(
                        "takeover",
                        ticket=ticket,
                        container=fresh,
                        old_access=cross,
                        actual=view,
                        old_finish=rejected,
                        row=lease(db, ra),
                    )
            assert not inventory("gates-released")[0]

            # Kill the pool manager, not the container. The orphan must be observable.
            with slot("pool", {}, "d" * 16, login) as lost:
                root, ticket, cid, receipt = launch(lost, a, "crash", "d" * 16)
                crash(lost)
            orphan = inventory("worker-dead")[0]
            assert orphan == {cid: "running"}
            until(lambda: not lease(db, root)["valid_time"])
            row = lease(db, root)
            assert (
                row["holder"] == ticket["holder"]
                and str(row["epoch"]) == ticket["offer"]["lease_epoch"]
            )
            start = time.perf_counter_ns()
            remove(run, cid)
            assert not inventory("orphan-reaped")[0]
            emit(
                "reap",
                row=row,
                old=cid,
                remove_and_list_ms=elapsed(start),
                read=dead(cid),
            )

            def healthy():
                return db.execute(
                    "SELECT count(*) FROM executor WHERE expires_at>clock_timestamp()"
                ).fetchone()[0]

            until(lambda: healthy() == 0)

            def counts():
                return db.execute("""SELECT (SELECT count(*) FROM task),(SELECT count(*) FROM event),
                    (SELECT count(*) FROM outbox),(SELECT count(*) FROM operation)""").fetchone()

            before = counts()
            denied = submit(a, "pool-down", 503)
            assert denied["error"]["code"] == "executor_unavailable"
            assert submit(a, "crash") == receipt
            path = "tasks/" + root
            snapshot = request(a, emit, path)
            after = counts()
            assert before == after and not inventory("no-pool")[0]
            request(
                a,
                emit,
                path + "/cancel",
                snapshot["allowed_actions"][0],
                "cancel-crash",
            )
            emit(
                "offline",
                healthy=healthy(),
                counts_before=before,
                counts_after=after,
                row=lease(db, root),
            )
            assert healthy() == 0 and "task.cancelled" in lease(db, root)["events"]

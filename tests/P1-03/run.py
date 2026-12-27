import json
import platform
import random
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import boto3
import psycopg
from botocore.exceptions import BotoCoreError, ClientError

from checkpoint import DDL, Blocked, Store, base, encode, load, save, sha, sweep
from cluster import BUCKET, FS, PG, cluster, db, docker, env, ready


def log(case, **data):
    print(
        json.dumps(dict(case=case, utc=datetime.now(UTC).isoformat(), **data)),
        flush=True,
    )


blob = random.Random(103).randbytes(1048576)


def dataset(n, receipt="ok"):
    return {
        "fixed": blob,
        "empty": b"",
        "same.txt": bytes([n]) * 16384,
        "state": encode(
            {
                "context": [1, n],
                "result": receipt,
                "pending": ["call2"],
                "watermark": n,
                "wait_version": n,
                "remaining": 42,
                "credential_ref": "c1",
            }
        ),
    }


def reject(fn, kind=Blocked):
    try:
        fn()
    except kind as e:
        return (
            e.response["Error"]["Code"]
            if isinstance(e, ClientError)
            else str(e)
            if isinstance(e, Blocked)
            else type(e).__name__
        )
    raise AssertionError("unexpected success")


def verify(c, s, j, n):
    current, entries, files = load(c, s, j)
    assert current == n and files == dataset(n)
    return entries


def take(c, j):
    return [
        r[0]
        for r in c.execute(
            """update outbox set taken=true where job=%s and not taken
        and step=(select head+1 from job where id=%s and allowed and running) returning step""",
            (j, j),
        )
    ]


def child(fault):
    with db() as c:
        s = Store()
        n, old, files = load(c, s, "main")
        op = c.execute(
            "select state,receipt from operation where job='main' and step=%s", (n + 1,)
        ).fetchone()
        if fault == "read":
            assert files == dataset(n)
            log(
                "restart",
                head=n,
                files={k: sha(v) for k, v in files.items()},
                state=json.loads(files["state"]),
                next_action="query_only"
                if op and op[0] == "unknown"
                else "save_receipt"
                if op
                else "scan",
                dispatch=[] if op else take(c, "main"),
            )
            return
        assert op == ("received", "ok")
        save(c, s, "main", n + 1, dataset(n + 1, op[1]), old, fault=fault)


def restart(action, code=0):
    r = subprocess.run(
        [sys.executable, __file__, action], check=False, capture_output=True, text=True
    )
    assert r.returncode == code, (r.returncode, r.stderr)
    return json.loads(r.stdout) if not code else code


def init(c, j):
    c.execute("insert into job(id) values(%s)", (j,))


def boundary(c, s):
    init(c, "main")
    old = save(c, s, "main", 1, dataset(1), {})
    assert take(c, "main") == [2]
    assert verify(c, s, "main", 1) == old
    calls = []

    class Peer(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Peer) as peer:
        threading.Thread(target=peer.serve_forever, daemon=True).start()

        def send(n, unknown=False):
            if not c.execute(
                "insert into operation values('main',%s,'sending',null) on conflict do nothing",
                (n,),
            ).rowcount:
                return False
            with urllib.request.urlopen(
                f"http://127.0.0.1:{peer.server_port}/{n}", data=b""
            ) as r:
                receipt = r.read().decode()
            c.execute(
                "update operation set state=%s,receipt=%s where step=%s",
                ("unknown" if unknown else "received", None if unknown else receipt, n),
            )

        send(2)
        for code, fault in enumerate(["during", "before", "after"], 71):
            prev = s.inventory()
            rc = restart(fault, code)
            result = restart("read")
            delta = set(s.inventory()) - set(prev)
            uploads = s.s.list_multipart_uploads(Bucket=BUCKET).get("Uploads", [])
            events = c.execute(
                "select step from event where job='main' order by step"
            ).fetchall()
            assert len(uploads) == int(code == 71)
            assert len(delta) == (0 if code == 71 else 3)
            assert result["head"] == (2 if code == 73 else 1)
            assert events == [(i,) for i in range(1, result["head"] + 1)]
            assert result["dispatch"] == ([3] if code == 73 else [])
            assert calls == ["/2"]
            for u in uploads:
                args = {"Bucket": BUCKET, "Key": u["Key"], "UploadId": u["UploadId"]}
                parts = s.s.list_parts(**args)["Parts"]
                assert parts[0]["Size"] == 16384
                s.s.abort_multipart_upload(**args)
            log(
                f"G06-0{code - 69}",
                fault=fault,
                exit=rc,
                added=sorted(delta),
                open_uploads=len(uploads),
                part_bytes=parts[0]["Size"] if uploads else 0,
                events=events,
                recovery=result,
                posts=list(calls),
            )
        new = verify(c, s, "main", 2)
        assert new["fixed"] == old["fixed"] and new["empty"] == old["empty"]
        assert new["same.txt"] != old["same.txt"]
        assert s.get(*old["same.txt"][:2]) == dataset(1)["same.txt"]
        duplicate = reject(lambda: save(c, s, "main", 2, dataset(2), old))
        repeat = restart("read")
        assert not repeat["dispatch"] and repeat["head"] == 2
        log("G06-01", v1=old, v2=new, duplicate=duplicate, repeat=repeat)
        send(3, True)
        reads = [restart("read") for _ in range(2)]
        assert all(r["next_action"] == "query_only" and r["head"] == 2 for r in reads)
        blocked = reject(lambda: save(c, s, "main", 3, dataset(3), new))
        assert send(2) is False and send(3) is False
        assert calls == ["/2", "/3"] and not take(c, "main")
        log("G02", unknown=reads, posts=calls, commit=blocked)
        peer.shutdown()
    return new


def damage(c, s, cid, new):
    key, h, _ = new["same.txt"]
    collision = reject(lambda: s.put(key, b"x"), ClientError)
    assert collision == "PreconditionFailed" and s.get(key, h) == dataset(2)["same.txt"]
    before = s.stats.copy()
    denied = [
        reject(lambda: load(c, s, "main", user="other")),
        reject(lambda: load(c, s, "main", task="other")),
    ]
    assert s.stats == before and denied == ["scope"] * 2
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            env["TEST_URL"] + "/" + BUCKET + "/" + key
        )
        raise AssertionError("public")
    except urllib.error.HTTPError as e:
        assert e.code == 403
        log(
            "X09-scope",
            anonymous=e.code,
            denied=denied,
            object_reads=0,
            collision=collision,
        )
    with c.transaction(force_rollback=True):
        c.execute("update checkpoint set digest='wrong' where job='main' and step=2")
        manifest_error = reject(lambda: load(c, s, "main"))
        assert manifest_error == "digest"
    log("G06-manifest", blocked=manifest_error)
    args = {"Bucket": BUCKET, "Key": key}
    s.s.delete_object(**args)
    missing = reject(lambda: load(c, s, "main"), ClientError)
    assert missing == "NoSuchKey"
    s.put(key, b"!" * 16384)
    corrupt = reject(lambda: load(c, s, "main"))
    assert corrupt == "digest"
    s.s.delete_object(**args)
    s.put(key, dataset(2)["same.txt"])
    init(c, "bad")
    bad = reject(lambda: save(c, s, "bad", 1, dataset(1), {}, fault="bad"))
    assert bad == "digest" and load(c, s, "bad")[0] == 0
    docker("stop", "-t", "2", cid)
    outage = reject(lambda: load(c, s, "main"), BotoCoreError)
    write = reject(lambda: save(c, s, "bad", 1, dataset(1), {}), BotoCoreError)
    docker("start", cid)
    # Docker may assign a different ephemeral port after restart.
    env["TEST_URL"] = "http://127.0.0.1:" + docker("port", cid, "9000").split(":")[-1]
    s.s = Store().s
    ready(s.s.list_buckets)
    verify(c, s, "main", 2)
    assert load(c, s, "bad")[0] == 0
    log(
        "G06-integrity",
        missing=missing,
        corrupt=corrupt,
        bad_upload=bad,
        offline=[outage, write],
        restored=2,
    )


def race(c, s):
    for change in [
        "due=clock_timestamp()",
        "generation=2",
        "allowed=false",
        "attempt=2",
        "revision=2",
        "stop=1",
        "running=false",
        "holder='B'",
    ]:
        j = "f" + str(len(s.inventory()))
        init(c, j)

        def invalidate(change=change, j=j):
            with db() as other:
                other.execute("update job set " + change + " where id=%s", (j,))

        reason = reject(lambda j=j: save(c, s, j, 1, dataset(1), {}, hook=invalidate))
        counts = [
            c.execute(
                "select count(*) from " + table + " where job=%s", (j,)
            ).fetchone()[0]
            for table in ["checkpoint", "event", "outbox"]
        ]
        assert counts == [0, 0, 0] and reason == "fence"
        log("X10", after_upload=change, reason=reason, checkpoint_event_dispatch=counts)
    init(c, "race")
    barrier = threading.Barrier(2, timeout=15)

    def compete(i):
        with db() as other:
            try:
                save(other, Store(), "race", 1, dataset(1), {}, hook=barrier.wait)
                return "won"
            except Blocked as e:
                return str(e)

    with ThreadPoolExecutor(2) as pool:
        outcomes = sorted(pool.map(compete, range(2)))
    assert (
        outcomes == ["fence", "won"] and take(c, "race") == [2] and not take(c, "race")
    )
    verify(c, s, "race", 1)
    log("G06-race", results=outcomes, dispatch=[2])


def benchmark(c, s):
    with tempfile.TemporaryDirectory() as temp:
        for backend, store in [("rustfs", s), ("local", Store(Path(temp)))]:
            for trial in range(5):
                order = ["full", "reuse"]
                for mode in order[:: 1 if trial % 2 == 0 else -1]:
                    j = backend[0] + str(trial) + mode[0]
                    init(c, j)
                    old = {}
                    for n in range(1, 5):
                        files = dataset(n)
                        store.stats.clear()
                        start = time.perf_counter_ns()
                        old = save(c, store, j, n, files, old, mode)
                        mid = time.perf_counter_ns()
                        writes = dict(store.stats)
                        store.stats.clear()
                        head, _, restored = load(c, store, j)
                        end = time.perf_counter_ns()
                        assert head == n and restored == files
                        inv = store.inventory(base(j))
                        log(
                            "sample",
                            backend=backend,
                            trial=trial,
                            mode=mode,
                            step=n,
                            save_ms=(mid - start) / 1e6,
                            restore_ms=(end - mid) / 1e6,
                            save=writes,
                            restore=dict(store.stats),
                            stored=sum(inv.values()),
                            objects=len(inv),
                        )
                    if store.root:
                        c.execute("delete from checkpoint where job=%s", (j,))


def clean(c, s, new):
    def gc(label):
        dead, first = sweep(c, s, set())
        time.sleep(0.25)
        _, second = sweep(c, s, dead)
        assert second["orphans"] == second["missing"] == 0
        log(label, first=first, after_grace=second)

    # Retire v1 while v2 still needs the unchanged data. Pin one retired artifact
    # between the candidate scan and the delete pass in a different transaction.
    oldkey = c.execute(
        """select key from ref where job='main' and step=1 and key like %s""",
        ("%/" + sha(dataset(1)["same.txt"]),),
    ).fetchone()[0]
    c.execute("delete from checkpoint where job='main' and step=1")
    dead, first = sweep(c, s, set())
    assert oldkey in dead
    with db() as other, other.transaction():
        other.execute("select pg_advisory_xact_lock_shared(103)")
        assert s.get(oldkey, sha(dataset(1)["same.txt"])) == dataset(1)["same.txt"]
        other.execute("insert into input values('s','target2',%s)", (oldkey,))
    time.sleep(0.25)
    _, second = sweep(c, s, dead)
    assert second["orphans"] == second["missing"] == 0
    assert s.get(oldkey, sha(dataset(1)["same.txt"])) == dataset(1)["same.txt"]
    assert verify(c, s, "main", 2) == new
    log(
        "G06-gc",
        first=first,
        after_grace=second,
        late_pin=oldkey,
        shared=new["fixed"][0],
    )
    keep = "o/w/u/other/target/1/root/1/" + sha(b"keep")
    s.put(keep, b"keep")
    c.execute("insert into input values('other','target',%s)", (keep,))
    with c.transaction():
        c.execute(
            "update job set allowed=false,running=false,stop=stop+1 where session_id='s'"
        )
        c.execute(
            "delete from outbox where job in (select id from job where session_id='s')"
        )
        c.execute(
            "delete from checkpoint where job in (select id from job where session_id='s')"
        )
        c.execute("delete from input where session_id='s'")
        c.execute(
            "delete from operation where state='received' and job in (select id from job where session_id='s')"
        )
    denied = reject(lambda: load(c, s, "main"))
    stale = reject(lambda: save(c, s, "race", 2, dataset(2), {}))
    assert denied == "scope" and stale == "fence" and not take(c, "main")
    left = c.execute("select * from operation").fetchall()
    assert left == [("main", 3, "unknown", None)]
    log("X09-delete", read=denied, late_commit=stale, verification_only=left)
    gc("X09-gc")
    assert s.get(keep, sha(b"keep")) == b"keep" and s.inventory() == {keep: 4}
    log("X09-other", retained=keep, bytes=4)
    c.execute("delete from input where session_id='other'")
    gc("teardown")
    assert not s.inventory() and not s.s.list_multipart_uploads(Bucket=BUCKET).get(
        "Uploads"
    )
    log("pass", objects=0, multipart=0)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions required")
    if len(sys.argv) > 1:
        child(sys.argv[1])
    else:
        with cluster() as cid, db() as c:
            root = Path(__file__).parent
            log(
                "environment",
                system=platform.platform(),
                python=platform.python_version(),
                boto3=boto3.__version__,
                psycopg=psycopg.__version__,
                postgres=PG,
                rustfs=FS,
                version=c.execute("show server_version").fetchone()[0],
                docker=docker(
                    "info",
                    "--format",
                    "{{.ServerVersion}} {{.Architecture}} {{.NCPU}} {{.MemTotal}}",
                ),
                source={
                    p.name: sha(p.read_bytes().replace(b"\r\n", b"\n"))
                    for p in sorted(root.glob("*.py"))
                },
            )
            c.execute(DDL)
            s = Store()
            new = boundary(c, s)
            damage(c, s, cid, new)
            race(c, s)
            benchmark(c, s)
            clean(c, s, new)

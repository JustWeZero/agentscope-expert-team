"""Paired mainline/candidate formal writes with one member and one live database."""

import io
import os
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx
from limits import HERE, MESSAGE, OUT, create, emit, members, meter, once, remember

ROOT = HERE.parents[2]
BASE = "7f4d021"
SERVER = """
import os,runpy,socket,threading,time
import uvicorn,psycopg
from pathlib import Path
from app.api import app
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.checkpoints import Store
from app import runner,tools

assert Path(runner.__file__).is_relative_to(Path.cwd())
suite=runpy.run_path(os.environ["TEST_SUITE"])
db=suite["DB"]
gateway=Gateway(Broker("live", []))
store=Store(db["client"](),os.environ["TEST_P112_BUCKET"])
with socket.socket() as sock,db["db"]() as admin,psycopg.connect(os.environ["TEST_RUNNER"],autocommit=True) as worker:
    sock.bind(("127.0.0.1",0))
    server=uvicorn.Server(uvicorn.Config(app,log_level="warning",access_log=False))
    thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]})
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive()
            time.sleep(.05)
        print("http://127.0.0.1:%s/api/v1/"%sock.getsockname()[1],flush=True)
        while (root:=input())!="stop":
            suite["execution"](worker,admin,gateway,store,root)
            print("done",flush=True)
    finally:
        server.should_exit=True
        thread.join(10)
        assert not thread.is_alive()
"""


@contextmanager
def pair(source, state):
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join([str(source), str(ROOT)]),
        "TEST_SUITE": str(ROOT / "tests/P2-04/server/trials.py"),
        "TEST_RUNNER": state.dsn,
    }
    with subprocess.Popen(
        [sys.executable, "-B", "-u", "-c", SERVER],
        cwd=source,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as child:
        try:
            url = child.stdout.readline().strip()
            assert url.startswith("http://127.0.0.1:")
            with httpx.Client(
                base_url=url,
                headers={"X-Requested-With": "aet-web"},
                cookies=state.user.cookies,
                trust_env=False,
                timeout=20,
            ) as client:
                yield client, child
        finally:
            if child.poll() is None:
                child.stdin.write("stop\n")
                child.stdin.flush()
            assert child.wait(timeout=20) == 0


def timed(client, route, body, samples, **headers):
    start = perf_counter()
    res = client.post(route, json=body, headers=headers).raise_for_status()
    elapsed = round(1000 * (perf_counter() - start), 2)
    assert res.headers["X-Request-ID"]
    if samples is not None:
        samples.append(elapsed)
    return res.json()


def exercise(state, client, worker, key, samples):
    from authority import response

    review = timed(client, "chat/preview", state.selection, samples.get("preview"))
    receipt = timed(
        client,
        "tasks",
        state.selection
        | {
            "message": MESSAGE,
            "command": "submit",
            "fingerprint": review["fingerprint"],
        },
        samples.get("submit"),
        **once(),
    )
    if "--requests" in sys.argv:
        return
    state.model.book.clear()
    with response(state, [remember(key)]):
        start = perf_counter()
        worker.stdin.write(receipt["root_id"] + "\n")
        worker.stdin.flush()
        assert worker.stdout.readline().strip() == "done"
        elapsed = round(1000 * (perf_counter() - start), 2)
    assert len(state.model.book) == 2
    if samples:
        samples["run"].append(elapsed)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=OUT) as checkout, members() as state:
        create(state)
        data = subprocess.check_output(
            [
                "git",
                "archive",
                "--format=zip",
                BASE,
                "app",
                "contracts",
                "deploy/runner",
            ],
            cwd=ROOT,
        )
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(checkout)
        with pair(checkout, state) as old, pair(ROOT, state) as new:
            workers = {"base": old, "candidate": new}
            request_only = "--requests" in sys.argv
            fields = (
                ["preview", "submit"] if request_only else ["preview", "submit", "run"]
            )
            # Stay below the 20-slot admission cap when no runner drains this queue.
            pairs = 8 if request_only else 6
            samples = {name: {k: [] for k in fields} for name in workers}
            for n in range(pairs + 1):
                for label in list(workers)[:: (-1 if n % 2 else 1)]:
                    exercise(
                        state,
                        *workers[label],
                        f"{label}-{n}",
                        samples[label] if n else {},
                    )
        assert meter(state) == ([] if request_only else [("native_memory", 14)])
        timings = {
            key: {k: median(v) for k, v in row.items()} for key, row in samples.items()
        }
        emit(
            "paired",
            base=BASE,
            ms=samples,
            median_ms=timings,
            ratio={
                k: round(timings["candidate"][k] / timings["base"][k], 3)
                for k in fields
            },
        )
        emit(
            "PASS",
            pairs=pairs,
            warmups=1,
            writes=0 if request_only else 14,
            duplicates=0,
        )

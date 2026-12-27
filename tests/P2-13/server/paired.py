"""Repeat mainline and candidate HTTP reads on exactly the same task and DB."""

import io
import os
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx
from performance import ROOT, chat, emit, members, request, setup

BASE = "cf7000d"
SERVER = """
import socket
import threading
import time
import uvicorn
from app.api import app

with socket.socket() as sock:
    sock.bind(("127.0.0.1",0))
    server=uvicorn.Server(uvicorn.Config(app,log_level="warning",access_log=False))
    worker=threading.Thread(target=server.run,kwargs={"sockets":[sock]})
    worker.start()
    while not server.started:
        assert worker.is_alive()
        time.sleep(.05)
    print("http://127.0.0.1:%s/api/v1/"%sock.getsockname()[1],flush=True)
    input()
    server.should_exit=True
    worker.join(10)
    assert not worker.is_alive()
"""


@contextmanager
def server(source, session):
    with subprocess.Popen(
        [sys.executable, "-B", "-u", "-c", SERVER],
        cwd=source,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=os.environ | {"PYTHONPATH": str(source)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as child:
        try:
            url = child.stdout.readline().strip()
            assert url.startswith("http://127.0.0.1:")
            with httpx.Client(
                base_url=url,
                headers={"X-Requested-With": "aet-web"},
                cookies=session.cookies,
                trust_env=False,
                timeout=20,
            ) as client:
                yield client
        finally:
            if child.poll() is None:
                child.stdin.write("stop\n")
                child.stdin.flush()
            assert child.wait(timeout=15) == 0


def compare():
    folder = Path(__file__).parent / ".runtime"
    folder.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=folder) as checkout, members() as state:
        data = subprocess.check_output(
            ["git", "archive", "--format=zip", BASE, "app", "contracts"], cwd=ROOT
        )
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            archive.extractall(checkout)
        path = "tasks/" + setup(state)["root_id"]
        samples = {"base": [], "candidate": []}
        with server(checkout, state.user) as old, server(ROOT, state.user) as new:
            views = {"base": old, "candidate": new}
            for client in views.values():
                assert request(client, path)["answer"] == chat.ANSWER
            for n in range(10):
                for label in list(views)[:: (-1 if n % 2 else 1)]:
                    start = perf_counter()
                    result = request(views[label], path)
                    samples[label].append(round((perf_counter() - start) * 1000, 2))
                    assert result["answer"] == chat.ANSWER
        elapsed = {key: median(values) for key, values in samples.items()}
        emit(
            "paired",
            base=BASE,
            ms=samples,
            median_ms=elapsed,
            ratio=round(elapsed["candidate"] / elapsed["base"], 3),
        )
        assert len(state.model.book) == 1 and state.admin.execute(
            "SELECT count(*) FROM model_call"
        ).fetchone() == (1,)
        emit("PASS", warmups=1, pairs=10, duplicates=0, extra_http=0)


if __name__ == "__main__":
    compare()

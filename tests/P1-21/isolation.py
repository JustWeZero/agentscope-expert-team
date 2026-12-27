"""Offline X07 filesystem and environment baseline on the deployed sandbox runtime."""

import base64
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from statistics import median
from threading import Event
from time import perf_counter_ns
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.sandbox.runtime import Runtime

PATH = "report"
PAYLOAD = b"x" * 65536


def emit(case, **data):
    print(json.dumps(dict(case=case, **data)), flush=True)


@contextmanager
def launch(runtime, instance):
    holder, allocation = uuid4(), uuid4()
    box = runtime.launch(holder, 1, allocation, instance)
    stop = Event()

    def pulse():
        assert box.exchange({"op": "ping", "ttl": 4.0}) == {"ok": True}

    def keep_alive():
        while not stop.wait(1):
            pulse()

    try:
        pulse()
        with ThreadPoolExecutor(max_workers=1) as worker:
            heartbeat = worker.submit(keep_alive)
            try:
                yield box
            finally:
                stop.set()
                heartbeat.result()
    finally:
        box.close()


def write(box, data):
    payload = base64.b64encode(data).decode("ascii")
    result = box.exchange({"op": "write", "path": PATH, "data": payload})
    assert result["bytes"] == len(data) and result["sha256"] == sha256(data).hexdigest()
    assert 0 < result["memory_peak_B"] <= 96 * 1024**2 and result["pids"] > 0


def read(box):
    return base64.b64decode(box.exchange({"op": "read", "path": PATH})["data"], validate=True)


def baseline():
    pool = uuid4()
    slots = [
        Runtime(pool, uuid4(), context="desktop-linux", arch="amd64")
        for _ in range(2)
    ]
    emit("environment", **slots[0].preflight())
    with (
        patch.dict(os.environ, AET_MASTER_KEY="fixture-only", X07_TOKEN="host-only"),
        launch(slots[0], "101") as first,
        launch(slots[1], "102") as second,
    ):
        assert first.cid != second.cid
        for box, instance in ((first, "101"), (second, "102")):
            actual = box.exchange({"op": "shell", "command": "instance"})
            assert actual == {"stdout": instance}, actual
            config, = json.loads(slots[0]._docker("container", "inspect", box.cid))
            names = {line.partition("=")[0] for line in config["Config"]["Env"]}
            assert not {"AET_MASTER_KEY", "X07_TOKEN"} & names
        write(first, b"first")
        write(second, b"second")
        assert read(first) == b"first" and read(second) == b"second"
    emit("isolation", path=PATH, independent_containers=2, host_variables_inherited=False)

    recovery = []
    for _ in range(5):
        with launch(slots[0], "101") as old:
            write(old, PAYLOAD)
            original = read(old)
            assert original == PAYLOAD
        start = perf_counter_ns()
        with launch(slots[0], "101") as fresh:
            assert fresh.cid != old.cid
            assert fresh.exchange({"op": "read", "path": PATH}) == {"error": "denied"}
            write(fresh, original)
            assert read(fresh) == PAYLOAD
            recovery.append((perf_counter_ns() - start) / 1_000_000)
    assert not slots[0]._docker("ps", "-aq", "--filter", f"label=aet.pool={pool}").strip()
    emit("recovery", bytes=len(PAYLOAD), samples_ms=recovery, median_ms=median(recovery))
    emit("PASS", cleanup=True)


if __name__ == "__main__":
    baseline()

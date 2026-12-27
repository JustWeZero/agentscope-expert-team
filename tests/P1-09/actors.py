"""Drive independent workers over stdio. An idle actor sends no heartbeats."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import AbstractContextManager
from pathlib import Path
from threading import Event
from typing import Self

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from app.worker import Worker
from contracts.worker import Offer, Ticket


class Actor(AbstractContextManager):
    pid: int
    holder: str

    def __init__(self, url: str, key: str):
        self._url = url
        self._key = key

    def __enter__(self) -> Self:
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-u", str(HERE / "actors.py")],
            cwd=HERE,
            env={"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            self.pid, self.holder = self.call(self._url, self._key)
            return self
        except BaseException:
            self._process.__exit__(*sys.exc_info())
            raise

    def call(self, op: str, *args):
        print(json.dumps([op, *args]), file=self._process.stdin, flush=True)
        reply = self._process.stdout.readline()
        if not reply:
            raise RuntimeError(f"Worker exited with status {self._process.wait()}")
        return json.loads(reply)

    def kill(self) -> None:
        if self._process.poll() is None:
            # On Windows a venv launcher can sit between Popen and the worker.
            if self.pid != self._process.pid:
                os.kill(self.pid, signal.SIGTERM)
            else:
                self._process.kill()
            self._process.wait(timeout=5)

    def __exit__(self, *exc) -> None:
        self._process.__exit__(*exc)


def run_probe(worker: Worker, seconds: float) -> dict[str, object]:
    result: dict[str, object] = {
        "ticket": None,
        "started": None,
        "stopped": None,
        "cancelled": False,
    }

    def probe(ticket: Ticket, cancelled: Event) -> None:
        result["ticket"] = ticket.model_dump(mode="json")
        result["started"] = time.monotonic()
        result["cancelled"] = cancelled.wait(seconds)
        result["stopped"] = time.monotonic()

    result["completed"] = worker.run_once(probe)
    return result


def invoke(worker: Worker, request: list):
    match request:
        case ["heartbeat"]:
            return worker.heartbeat()
        case ["offer", *args]:
            return worker.offer(*args)
        case ["claim", offer]:
            return worker.claim(Offer.model_validate_json(json.dumps(offer)))
        case [("start" | "renew" | "finish") as op, ticket]:
            return getattr(worker, op)(Ticket.model_validate_json(json.dumps(ticket)))
        case ["run", seconds]:
            return run_probe(worker, seconds)
        case _:
            raise ValueError("unknown worker command")


if __name__ == "__main__":
    url, key = json.loads(input())
    with Worker(url, key) as worker:
        print(json.dumps([os.getpid(), str(worker.holder)]))
        for line in sys.stdin:
            try:
                reply = invoke(worker, json.loads(line))
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 401:
                    raise
                reply = False
            if isinstance(reply, (Offer, Ticket)):
                reply = reply.model_dump(mode="json")
            print(json.dumps(reply))

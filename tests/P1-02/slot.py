"""Trusted lab process. One slot owns at most one disposable container."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

HERE = Path(__file__).resolve().parent
IMAGE = "python@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b"
GUEST = (HERE / "guest.py").read_text("utf8")
LABEL = "aet.p102.run"
DOCKER = ["docker", "--context", "desktop-linux" if os.name == "nt" else "default"]
ARCH = os.environ.get("P102_ARCH", "amd64")
assert ARCH in ("amd64", "arm64")
RESTRICT = [
    "--platform=linux/" + ARCH,
    "--pull=never",
    "--read-only",
    "--user=65532:65532",
    "--ipc=none",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--pids-limit=32",
    "--cpus=0.5",
    "--memory=96m",
    "--memory-swap=96m",
    "--restart=no",
    "--tmpfs=/work:rw,noexec,nosuid,nodev,size=4m,mode=0700,uid=65532,gid=65532",
    "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=2m,mode=0700,uid=65532,gid=65532",
    "--workdir=/work",
]


def docker(*args, data=b""):
    return (
        subprocess.run(
            [*DOCKER, *args], input=data, stdout=subprocess.PIPE, check=True, timeout=35
        )
        .stdout.decode()
        .strip()
    )


def guest(cid, op, *args, data=b""):
    return json.loads(
        docker("exec", "-i", cid, "python", "-I", "-c", GUEST, op, *args, data=data)
    )


def elapsed(t0):
    return round((time.perf_counter_ns() - t0) / 1e6, 3)


def remove(run, cid):
    labels = json.loads(
        docker(
            "inspect", "--type=container", "--format", "{{json .Config.Labels}}", cid
        )
    )
    assert labels[LABEL] == run and labels["aet.p102.role"] in ("box", "peer", "client")
    assert docker("rm", "-f", cid) == cid


class Slot:
    def __init__(self, run, scope, marker, login=None, pin=None):
        self.run, self.scope, self.marker = run, scope, marker
        self.cid = None
        self.session = None
        self.ticket = None
        self.digest = pin
        if login:
            sys.path.insert(0, str(HERE.parents[1]))
            from app.worker import Worker

            self.session = Worker(*login).__enter__()

    def start(self, variable):
        assert self.cid is None
        env = [] if variable is None else ["--env", "SAME_NAME=" + variable]
        self.cid = docker(
            "run",
            "-d",
            *RESTRICT,
            "--network=none",
            "--label",
            LABEL + "=" + self.run,
            "--label",
            "aet.p102.role=box",
            "--name",
            "p102-" + self.run + "-" + uuid4().hex[:8],
            *env,
            IMAGE,
            "sleep",
            "600",
        )
        return self.cid

    def drop(self):
        if self.cid:
            remove(self.run, self.cid)
            self.cid = None

    def handle(self, op, *args):
        if op == "hello":
            return {
                "pid": os.getpid(),
                "holder": str(self.session.holder) if self.session else None,
            }
        if op == "claim":
            assert self.ticket is None
            offer = self.session.offer()
            ticket = self.session.claim(offer)
            assert ticket and self.session.start(ticket)
            self.ticket = ticket
            self.scope = ticket.model_dump(mode="json")
            return self.scope
        if op == "finish":
            return self.session.finish(self.ticket)
        if op == "release":
            self.drop()
            return {"removed": True}
        caller, *args = args
        if caller != self.scope:
            return {"denied": "scope"}
        if self.session:
            assert self.ticket
            if not self.session.heartbeat() or not self.session.renew(self.ticket):
                self.drop()
                return {"denied": "lease", "renewed": False}
        result = self.probe(op, *args)
        if self.session and not self.session.renew(self.ticket):
            self.drop()
            return {"denied": "lease", "renewed": False}
        return result

    def probe(self, op, *args):
        # The immutable execution message survives takeover. The live ticket does not.
        owner = self.scope["offer"]["message"] if self.session else self.scope
        if op == "boot":
            start = time.perf_counter_ns()
            cid = self.start(None if self.scope.get("child") else "env-" + self.marker)
            run_ms = elapsed(start)
            ready = guest(cid, "ready")
            return {
                "cid": cid,
                "ready": ready,
                "run_ms": run_ms,
                "cold_ms": elapsed(start),
            }
        if op == "save":
            payload = docker("exec", self.cid, "cat", "same/report").encode("ascii")
            self.digest = hashlib.sha256(payload).hexdigest()
            return {
                "bytes": len(payload),
                "sha256": self.digest,
                "data": base64.b64encode(payload).decode(),
                "owner": owner,
                "step": 1,
            }
        if op == "restore":
            (saved,) = args
            if saved["owner"] != owner or saved["step"] != 1:
                return {"denied": "owner"}
            payload = base64.b64decode(saved["data"], validate=True)
            if (
                len(payload) != saved["bytes"]
                or hashlib.sha256(payload).hexdigest() != self.digest
                or saved["sha256"] != self.digest
            ):
                return {"denied": "digest"}
            start = time.perf_counter_ns()
            cid = self.start(None)
            run_ms = elapsed(start)
            progress = guest(cid, "next", data=payload)
            return {
                "cid": cid,
                "progress": progress,
                "run_ms": run_ms,
                "inside_ms": elapsed(start),
            }
        if op == "background":
            docker(
                "exec",
                "-d",
                self.cid,
                "/bin/sh",
                "-c",
                "trap '' TERM; while :; do sleep 1; done",
            )
            return docker("top", self.cid, "-eo", "pid,ppid,comm")
        if op == "inspect":
            return guest(self.cid, op, self.marker, *args)
        if op == "seed":
            return guest(self.cid, op, self.marker)
        if op == "dial":
            return guest(self.cid, op, *args)
        raise ValueError(op)

    def close(self):
        self.drop()
        if self.session:
            self.session.__exit__(None, None, None)


if __name__ == "__main__":
    assert __debug__
    slot = Slot(*json.loads(input()))
    try:
        for line in sys.stdin:
            print(json.dumps(slot.handle(*json.loads(line))), flush=True)
    finally:
        slot.close()

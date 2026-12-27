"""Only disposable P1-02 fixtures and independently launched processes."""

import json
import os
import platform
import secrets
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "P1-02"))
os.environ["P102_ARCH"] = os.environ.get("P110_ARCH", "amd64")
import lab
import live
from slot import docker

ARCH = os.environ.get("P110_ARCH", "amd64")
POOL = str(uuid4())
OUT = HERE / ".runtime" / POOL
TAG = "label=aet.pool=" + POOL
lab.OUT = OUT
DOCKER = lab.DOCKER
ENV = {
    k: os.environ[k]
    for k in (
        "SystemRoot",
        "PATH",
        "USERPROFILE",
        "HOME",
        "TEMP",
        "TMP",
        "APPDATA",
        "LOCALAPPDATA",
    )
    if k in os.environ
}
DENIED = {"error": "denied"}


def emit(case, **values):
    row = dict(case=case, utc=datetime.now(UTC).isoformat(), **values)
    with (OUT / "evidence.jsonl").open("a", encoding="utf8", newline="\n") as log:
        print(json.dumps(row, ensure_ascii=False, default=str), file=log)
    if case not in {"http", "role_denied", "runtime", "role", "task", "probe", "bound"}:
        print(case, values.get("stage", ""), flush=True)


def digest(payload):
    return sha256(payload).hexdigest()


def sources():
    files = [
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("contracts/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        *ROOT.glob("deploy/runner/*.py"),
        ROOT / "uv.lock",
    ]
    for name in ("P1-10", "P1-02", "P1-08", "P1-09", "P1-04"):
        files.extend((HERE.parent / name).glob("*.py"))
    return {
        p.relative_to(ROOT).as_posix(): digest(p.read_text("utf8").encode())
        for p in sorted(files)
    }


def start():
    assert __debug__ and ARCH in ("amd64", "arm64") and os.name == "nt"
    OUT.mkdir(parents=True)
    print(OUT, flush=True)
    versions = sources()
    info = json.loads(docker("info", "--format", "{{json .}}"))
    assert info["Architecture"] == "x86_64"
    emit(
        "environment",
        pool=POOL,
        host=platform.platform(),
        python=platform.python_version(),
        command=f"P110_ARCH={ARCH} uv run --frozen python tests/P1-10/run.py",
        pid=os.getpid(),
        head=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        sources_lf=versions,
        engine={
            k: info[k]
            for k in (
                "ServerVersion",
                "OperatingSystem",
                "Architecture",
                "KernelVersion",
                "NCPU",
                "MemTotal",
                "CgroupVersion",
                "DefaultRuntime",
            )
        },
        platform=ARCH,
        emulation=ARCH == "arm64",
        control_tag=lab.TAG,
    )
    assert not inventory("start")
    return versions


def boxes():
    rows = docker(
        "ps",
        "-a",
        "--no-trunc",
        "--filter",
        TAG,
        "--format",
        '{{.ID}} {{.State}} {{.Names}} {{.Label "aet.holder"}} {{.Label "aet.epoch"}} {{.Label "aet.allocation"}}',
    )
    return {
        cid: {
            "state": state,
            "name": name,
            "holder": h,
            "epoch": epoch,
            "allocation": a,
        }
        for cid, state, name, h, epoch, a in map(str.split, rows.splitlines())
    }


def inventory(stage):
    rows = boxes()
    emit(
        "runtime",
        stage=stage,
        containers=rows,
        active=sum(
            b["state"] not in {"exited", "dead", "created"} for b in rows.values()
        ),
    )
    return rows


def until(fn, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := fn():
            return value
        time.sleep(0.08)
    raise TimeoutError(fn.__name__)


def cli(action, slot=None, context="desktop-linux", emulate=None):
    cmd = [
        sys.executable,
        "-E",
        "-s",
        "-u",
        "-m",
        "app.sandbox",
        action,
        "--pool",
        POOL,
        "--arch",
        ARCH,
        "--context",
        context,
    ]
    if slot:
        cmd += ["--slot", slot]
    if emulate if emulate is not None else ARCH == "arm64":
        cmd += ["--emulate"]
    return cmd


def reap():
    return json.loads(
        subprocess.check_output(cli("reap"), cwd=ROOT, env=ENV, timeout=40)
    )


def final():
    try:
        if boxes():
            until(
                lambda: all(
                    r["state"] in ("exited", "dead", "created")
                    for r in boxes().values()
                ),
                35,
            )
            emit("emergency", removed=reap())
        assert not inventory("after-final-sweep")
        for resource in ("network", "volume"):
            assert not docker(resource, "ls", "--filter", TAG, "-q")
    finally:
        lab.cleanup()


def line(proc):
    raw = proc.stdout.readline()
    if not raw:
        raise RuntimeError("child exited")
    return json.loads(raw)


def post(proc, request):
    print(json.dumps(request, separators=(",", ":")), file=proc.stdin, flush=True)


@contextmanager
def scheduler(dsn, lease, health=12):
    probe, key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    with subprocess.Popen(
        [sys.executable, "-I", "-u", str(HERE / "service.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={"SystemRoot": os.environ["SystemRoot"]},
    ) as proc:
        post(proc, [dsn, probe, key, health, lease])
        pid, port = line(proc)
        emit("scheduler", pid=pid, lease_s=lease, health_s=health, port=port)
        try:
            yield f"http://127.0.0.1:{port}", key, probe
        finally:
            proc.communicate("\n", timeout=15)
            assert proc.returncode == 0
            emit("scheduler_exit", pid=pid, code=proc.returncode)


class Actor:
    extra_args = ()

    def __init__(self, login, slot=None, context="desktop-linux", config=None):
        url, key, _ = login
        self.slot = slot or str(uuid4())
        self.proc = subprocess.Popen(
            [*cli("serve", self.slot, context), "--url", url, *self.extra_args],
            cwd=ROOT,
            env=ENV
            | {"SANDBOX_KEY": key}
            | ({"DOCKER_CONFIG": config} if config else {}),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf8",
        )

    def __enter__(self):
        self.hello = line(self.proc)
        if "error" in self.hello:
            self.proc.communicate(timeout=10)
            raise RuntimeError(self.hello)
        self.pid = self.hello["pid"]
        assert self.pid != os.getpid()
        self.holder = self.hello["holder"]
        return self

    def __exit__(self, *exc):
        if self.proc.poll() is None:
            self.proc.communicate(timeout=35)
            if not exc[0]:
                assert self.proc.returncode == 0
        else:
            self.proc.communicate()

    def kill(self):
        os.kill(self.pid, signal.SIGTERM)
        assert self.proc.wait(timeout=8) != 0
        emit(
            "process_killed",
            pid=self.pid,
            slot=self.slot,
            holder=self.holder,
            exit=self.proc.returncode,
        )

    def request(self, op, **params):
        post(self.proc, {"op": op, **params})
        return line(self.proc)

    def call(self, op, **params):
        response = self.request(op, **params)
        assert response.keys() == {"result"}, (
            op,
            response.get("error"),
            response.get("reason"),
        )
        return response["result"]

    def deny(self, op, **params):
        response = self.request(op, **params)
        assert response == DENIED, (op, response.keys())
        return response["error"]


class User:
    def __init__(self, base, accounts, who):
        self.client = httpx.Client(
            base_url=base,
            headers={"X-Requested-With": "aet-web"},
            trust_env=False,
            timeout=10,
        )
        self.resource = "1" if who == "owner" else "2"
        assert (
            live.request(self.client, emit, "auth/login", accounts[who])["workspace_id"]
            == "1"
        )

    def submit(self, key, status=200, conversation=None):
        body = {
            "command": "submit",
            "resource_id": self.resource,
            "version": 1,
            "message": "P1-10 " + key,
        }
        if conversation:
            body["conversation_id"] = conversation
        r = live.request(self.client, emit, "tasks", body, key, status)
        if status == 503:
            assert r["error"]["code"] == "executor_unavailable"
        return r

    def cancel(self, receipt):
        path = "tasks/" + receipt["root_id"]
        snapshot = live.request(self.client, emit, path)
        return live.request(
            self.client,
            emit,
            path + "/cancel",
            snapshot["allowed_actions"][0],
            "cancel-" + receipt["root_id"],
        )


def healthy(db):
    return db.execute(
        "SELECT count(*) FROM executor WHERE isolation='sandbox' AND expires_at>clock_timestamp()"
    ).fetchone()[0]


def terminal(db, stage):
    rows = db.execute("""SELECT t.scope_id,t.task_id,t.attempt_no,t.lease_epoch,t.state,t.holder,t.due,
         jsonb_agg(jsonb_build_array(e.event_id,e.kind,e.lease_epoch,e.occurred_at) ORDER BY e.event_id)
         FROM task t JOIN event e USING(scope_id,task_id,attempt_no)
         GROUP BY t.scope_id,t.task_id ORDER BY t.task_id""").fetchall()
    counts = db.execute("""SELECT (SELECT count(*) FROM active_leases),
        (SELECT count(*) FROM task WHERE state='done' AND (holder IS NOT NULL OR due IS NOT NULL OR claimed_at IS NOT NULL)),
        (SELECT count(*) FROM operation), (SELECT count(*) FROM outbox WHERE consumed_at IS NULL)""").fetchone()
    runtime = inventory(stage)
    emit(
        "terminal",
        stage=stage,
        rows=rows,
        active_leases_done_slots_operations_pending=counts,
        containers=len(runtime),
    )
    assert not runtime and counts[:3] == (0, 0, 0)
    for _, _, _, epoch, state, holder, due, events in rows:
        assert holder is None and due is None and state in ("done", "cancelled")
        assert sum(e[1] == "task.done" for e in events) == int(state == "done")
        assert events[-1][1] == "task." + state
        if state == "done":
            assert events[-1][2] == epoch

"""P1-02 only. Compare an in-process Docker client with isolated worker processes."""

import hashlib
import json
import os
import platform
import shutil
import signal
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from slot import (
    ARCH,
    DOCKER,
    HERE,
    IMAGE,
    LABEL,
    RESTRICT,
    Slot,
    docker,
    elapsed,
    guest,
    remove,
)

RUN = uuid4().hex
TAG = LABEL + "=" + RUN
OUT = HERE / ".runtime" / RUN
ROOT = HERE.parents[1]
MODES = ("local", "pool")


def emit(case, **fields):
    row = dict(case=case, utc=datetime.now(UTC).isoformat(), **fields)
    with (OUT / "evidence.jsonl").open("a", encoding="utf8", newline="\n") as log:
        print(json.dumps(row, default=str, ensure_ascii=False), file=log)
    if case in {
        "sample",
        "PASS",
        "summary",
        "failure",
        "offline",
        "reap",
        "trial",
        "invalidated",
    }:
        print(
            case,
            fields if case != "sample" else (fields["mode"], fields["recovery_ms"]),
            flush=True,
        )


def inventory(stage):
    rows = docker(
        "ps",
        "-a",
        "--no-trunc",
        "--filter",
        "label=" + TAG,
        "--format",
        '{{.ID}} {{.State}} {{.Names}} {{.Label "aet.p102.role"}}',
    )
    nets = docker(
        "network", "ls", "--no-trunc", "--filter", "label=" + TAG, "--format", "{{.ID}}"
    )
    volumes = docker("volume", "ls", "--filter", "label=" + TAG, "-q")
    boxes = {
        cid: state
        for cid, state, name, role in map(str.split, rows.splitlines())
        if role == "box"
    }
    emit(
        "runtime",
        stage=stage,
        filter=TAG,
        ps_all=rows.splitlines(),
        networks=nets.splitlines(),
        volumes=volumes.splitlines(),
        active=sum(x not in ("exited", "dead", "created") for x in boxes.values()),
    )
    return boxes, rows.splitlines(), nets.splitlines(), volumes.splitlines()


def cleanup():
    _, rows, nets, _ = inventory("before-final-sweep")
    for line in rows:
        remove(RUN, line.split()[0])
    for net in nets:
        labels = json.loads(
            docker("network", "inspect", "--format", "{{json .Labels}}", net)
        )
        assert labels[LABEL] == RUN
        docker("network", "rm", net)
    assert not any(inventory("after-final-sweep"))


@contextmanager
def slot(mode, scope, marker, login=None, pin=None):
    init = (RUN, scope, marker, login, pin)
    if mode == "local":
        direct = Slot(*init)
        try:
            yield direct.handle
        finally:
            direct.close()
        return
    assert mode == "pool"
    env = {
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
    with subprocess.Popen(
        [sys.executable, "-E", "-s", "-u", str(HERE / "slot.py")],
        cwd=HERE,
        env=env | {"P102_ARCH": ARCH},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        print(json.dumps(init), file=proc.stdin, flush=True)

        def call(*request):
            print(json.dumps(request), file=proc.stdin, flush=True)
            line = proc.stdout.readline()
            if not line:
                raise RuntimeError("pool process exited")
            return json.loads(line)

        pid = call("hello")["pid"]
        assert pid != os.getpid()
        call.process = proc
        try:
            yield call
        finally:
            if proc.poll() is None:
                proc.stdin.close()
                assert proc.wait(timeout=45) == 0
            else:
                emit("worker_exit", pid=pid, returncode=proc.returncode)


def crash(worker):
    pid = worker("hello")["pid"]
    assert pid != os.getpid()
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
    # Wait for the venv launcher as well, without killing by process name.
    status = worker.process.wait(timeout=5)
    assert status != 0
    emit("worker_killed", pid=pid, returncode=status)


def check_ready(r):
    assert r["machine"] == {"amd64": "x86_64", "arm64": "aarch64"}[ARCH]
    assert (
        r["uid"] == r["gid"] == 65532
        and r["caps"] == 0
        and r["nnp"] == 1
        and r["seccomp"] == 2
    )
    assert (
        r["cwd"] == "/work"
        and r["files"] == r["tmp"] == []
        and r["interfaces"] == ["lo"]
    )
    assert r["limits"] == {
        "cpu.max": "50000 100000",
        "pids.max": "32",
        "memory.max": "100663296",
    }
    assert (
        r["noexec"] == 13
        and r["/root-write"] == r["/etc/write"] == 30
        and not r["socket"]
    )
    assert set(r["env"]) <= {
        "PATH",
        "HOME",
        "LANG",
        "GPG_KEY",
        "HOSTNAME",
        "PYTHON_SHA256",
        "PYTHON_VERSION",
        "SAME_NAME",
    }
    assert len(r["mounts"]) == 2 and all(
        "tmpfs" in m and "noexec" in m for m in r["mounts"]
    )


def verify_copy(result, old, mark, expected):
    p = result["progress"]
    assert (
        result["cid"] != old
        and p["bytes"] == 65536
        and p["sha256"] == expected
        and p["head"] == mark
    )
    assert (
        p["step"] == 2
        and p["files"] == ["report"]
        and p["tmp"] == []
        and p["variable"] == "unset"
    )
    assert 0 < p["memory_peak_B"] <= 96 * 1024**2 and p["cpu_us"] > 0


@contextmanager
def receiver():
    net = docker("network", "create", "--internal", "--label", TAG, "p102-" + RUN)
    peer = docker(
        "run",
        "-d",
        *RESTRICT,
        "--label",
        TAG,
        "--label",
        "aet.p102.role=peer",
        "--network",
        net,
        IMAGE,
        "python",
        "-u",
        "-m",
        "http.server",
        "8123",
        "--bind",
        "0.0.0.0",
    )
    # A running container does not mean the server is listening, especially under emulation.
    start = time.perf_counter_ns()
    while "Serving HTTP on" not in docker("logs", peer):
        assert elapsed(start) < 30000, "receiver did not bind"
        time.sleep(0.1)
    address = docker(
        "inspect",
        "--format",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
        peer,
    )
    client = docker(
        "run",
        "-d",
        *RESTRICT,
        "--label",
        TAG,
        "--label",
        "aet.p102.role=client",
        "--network",
        net,
        IMAGE,
        "sleep",
        "600",
    )
    for stage in ("before", "after"):
        dial = guest(client, "dial", address)
        emit("positive", stage=stage, dial=dial)
        assert dial["errno"] == 0 and dial["reply"].startswith("HTTP/1.0 200")
        if stage == "before":
            yield address
    logs = subprocess.check_output(
        [*DOCKER, "logs", peer], stderr=subprocess.STDOUT, text=True, timeout=10
    )
    emit("receiver", peer=peer, logs=logs)
    assert logs.count("GET / ") == 2
    remove(RUN, client)
    remove(RUN, peer)


def matrix(mode, address):
    emit("trial", mode=mode)
    a = {
        "org": 1,
        "workspace": 1,
        "user": 1,
        "instance": "a",
        "name": "same",
        "task": 1,
        "attempt": 1,
        "child": None,
        "epoch": 1,
    }
    scopes = [
        a,
        dict(a, user=2),
        dict(a, instance="b"),
        dict(a, child="delegate/1"),
        dict(a, task=2),
        dict(a, attempt=2),
    ]
    marks = [uuid4().hex[:16] for _ in scopes]
    with ExitStack() as stack, ThreadPoolExecutor(6) as pool:
        workers = [
            stack.enter_context(slot(mode, k, m))
            for k, m in zip(scopes, marks, strict=True)
        ]

        def parallel(op):
            return list(pool.map(lambda w, k: w(op, k), workers, scopes))

        pids = [w("hello")["pid"] for w in workers]
        assert len(set(pids)) == (6 if mode == "pool" else 1)
        boots = parallel("boot")
        emit("X07-01", mode=mode, scopes=scopes, marks=marks, workers=pids, boots=boots)
        for b in boots:
            check_ready(b["ready"])
        for ns in ("pid", "mnt", "net", "ipc"):
            assert len({b["ready"]["namespaces"][ns] for b in boots}) == len(scopes)
        seeded = parallel("seed")
        boxes = inventory(mode + "-concurrent")[0]
        assert boxes == {b["cid"]: "running" for b in boots}
        for idx, (w, k, m) in enumerate(zip(workers, scopes, marks, strict=True)):
            others = [token for token in marks if token != m]
            result = w("inspect", k, *others)
            cross = [
                (j, w("inspect", other), w("seed", other), w("save", other))
                for j, other in enumerate(scopes)
                if other != k
            ]
            dial = w("dial", k, address)
            emit(
                "X07-02",
                mode=mode,
                index=idx,
                seed=seeded[idx],
                actual=result,
                cross=cross,
                dial=dial,
            )
            assert all(d == {"denied": "scope"} for _, *checks in cross for d in checks)
            assert len(result["reads"]) == 4 * len(others)
            assert all(
                rc == 1 and not out and "No such file" in err
                for rc, out, err in result["reads"].values()
            )
            assert (
                result["head"] == m
                and result["own"] == m * 2
                and result["work"] == sorted(["report", m])
                and result["tmp"] == [m]
            )
            assert result["shell"] == "/work:" + ("unset" if k["child"] else "env-" + m)
            assert result["process_env"] == (
                [] if k["child"] else ["SAME_NAME=env-" + m]
            )
            assert dial == {"endpoint": address, "errno": 101, "reply": ""}
        for field in ("org", "workspace", "epoch"):
            assert workers[0]("inspect", a | {field: 2}) == {"denied": "scope"}
        first = workers[0]
        saved = first("save", a)
        foreign = workers[1]("save", scopes[1])
        first("release")
        old = boots[0]["cid"]
        remaining = inventory(mode + "-destroyed")[0]
        assert old not in remaining and len(remaining) == 5
        denied = [
            first("restore", a, foreign),
            first("restore", a, foreign | {"owner": a}),
            first("restore", a, saved | {"data": ""}),
            first("restore", a, saved | {"step": 0}),
        ]
        emit("G06-01", mode=mode, old=old, denied=denied)
        assert [v["denied"] for v in denied] == ["owner", "digest", "digest", "owner"]
        assert inventory(mode + "-rejected")[0] == remaining
        rebuilt = first("restore", a, saved)
        verify_copy(rebuilt, old, marks[0], seeded[0]["sha256"])
        survivors = [workers[i]("inspect", scopes[i], marks[0]) for i in range(1, 6)]
        emit("G06-02", mode=mode, restored=rebuilt, survivors=survivors)
        assert [s["head"] for s in survivors] == marks[1:]
    assert not inventory(mode + "-released")[0]


def sample(mode, i):
    scope = {
        "org": 1,
        "workspace": 1,
        "user": 1,
        "instance": "bench",
        "task": i,
        "attempt": 1,
        "epoch": 1,
    }
    mark = f"{i:016x}"
    with slot(mode, scope, mark) as w:
        cold_start = time.perf_counter_ns()
        boot = w("boot", scope)
        cold_end = time.perf_counter_ns()
        cold = round((cold_end - cold_start) / 1e6, 3)
        check_ready(boot["ready"])
        written = w("seed", scope)
        saved = w("save", scope)
        assert (
            written["bytes"] == saved["bytes"] == 65536
            and written["sha256"] == saved["sha256"]
        )
        path = OUT / f"{mode}-{i}.json"
        path.write_text(json.dumps(saved), encoding="ascii")
        w("release")
        assert not inventory(f"{mode}-{i}-old-removed")[0]
        start = time.perf_counter_ns()
        # The slot is available. Read the trusted fixture, then request a fresh container.
        obj = json.loads(path.read_text(encoding="ascii"))
        read_ms = elapsed(start)
        restored = w("restore", scope, obj)
        progress = time.perf_counter_ns()
        recovery = round((progress - start) / 1e6, 3)
        verify_copy(restored, boot["cid"], mark, written["sha256"])
        emit(
            "sample",
            mode=mode,
            index=i,
            scope=scope,
            cold_ms=cold,
            cold_ns=[cold_start, cold_end],
            boot=boot,
            resource_ns=start,
            progress_ns=progress,
            copy_read_ms=read_ms,
            copy_json_B=path.stat().st_size,
            object=written,
            recovery_ms=recovery,
            restored=restored,
        )
        path.unlink()
    assert not inventory(f"{mode}-{i}-released")[0]
    p = restored["progress"]
    return {
        "cold_ms": cold,
        "recovery_ms": recovery,
        "run_ms": restored["run_ms"],
        "memory_peak_B": p["memory_peak_B"],
        "cpu_us": p["cpu_us"],
        "pids": p["pids"],
    }


def sources():
    files = [
        *HERE.glob("*.py"),
        *ROOT.glob("app/**/*.py"),
        *ROOT.glob("contracts/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        ROOT / "uv.lock",
        *(HERE.parent / "P1-09").glob("*.py"),
        HERE.parent / "P1-08/run.py",
        HERE.parent / "P1-08/checks.py",
        HERE.parent / "P1-04/cluster.py",
    ]
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(
            p.read_text("utf8").encode()
        ).hexdigest()
        for p in sorted(files)
    }


def setup():
    assert not any(inventory("start"))
    info = json.loads(docker("info", "--format", "{{json .}}"))
    image = json.loads(
        docker("image", "inspect", "--platform", "linux/" + ARCH, IMAGE)
    )[0]
    emit(
        "environment",
        run=RUN,
        host=platform.platform(),
        python=platform.python_version(),
        pid=os.getpid(),
        tools=[
            x
            for x in ("docker", "podman", "nerdctl", "runsc", "wsl", "kubectl")
            if shutil.which(x)
        ],
        command="uv run --frozen python tests/P1-02/lab.py",
        P102_ARCH=ARCH,
        docker=DOCKER,
        head=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        sources_lf=sources(),
        runtime={
            k: info[k]
            for k in (
                "OperatingSystem",
                "ServerVersion",
                "KernelVersion",
                "Architecture",
                "NCPU",
                "MemTotal",
                "CgroupVersion",
                "DefaultRuntime",
            )
        },
        runtimes=sorted(info["Runtimes"]),
        version=docker(
            "version", "--format", "{{.Server.Version}} {{.Client.Version}}"
        ),
        image=IMAGE,
        manifest=image["Descriptor"]["digest"],
        image_id=image["Id"],
        arch=image["Architecture"],
        flags=RESTRICT,
        baseline=None,
    )
    assert (
        info["OSType"] == "linux"
        and info["Architecture"] == "x86_64"
        and info["CgroupVersion"] == "2"
    )
    assert image["Architecture"] == ARCH and not image["Config"].get("Volumes")


if __name__ == "__main__":
    assert __debug__
    OUT.mkdir(parents=True)
    print(OUT, flush=True)
    setup()
    try:
        with receiver() as address:
            for mode in MODES:
                matrix(mode, address)
            from live import gates

            gates(slot, crash, emit, inventory, OUT, RUN, address)
        rows = {mode: [] for mode in MODES}
        for i in range(1, 6):
            for mode in MODES:
                rows[mode].append(sample(mode, i))
        for mode, items in rows.items():
            stats = {k: sorted(v[k] for v in items) for k in items[0]}
            emit(
                "summary",
                mode=mode,
                count=len(items),
                min_median_max={
                    k: [min(v), statistics.median(v), max(v)] for k, v in stats.items()
                },
            )
    except BaseException as exc:
        import traceback

        emit(
            "failure",
            error=type(exc).__name__,
            location=[
                (Path(f.filename).name, f.lineno, f.name)
                for f in traceback.extract_tb(exc.__traceback__)
            ],
        )
        raise
    finally:
        cleanup()
    emit("PASS", shutdown=True)

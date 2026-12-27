"""Executed only inside the disposable Linux container via python -I -c."""

import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path


def shell(script, *args):
    return subprocess.check_output(
        ["/bin/sh", "-euc", script, "probe", *args], text=True
    ).strip()


def usage():
    cg = Path("/sys/fs/cgroup")
    cpu = (cg / "cpu.stat").read_text().split()
    return {
        "memory_peak_B": int((cg / "memory.peak").read_text()),
        "memory_current_B": int((cg / "memory.current").read_text()),
        "cpu_us": int(cpu[cpu.index("usage_usec") + 1]),
        "pids": int((cg / "pids.current").read_text()),
    }


op, *args = sys.argv[1:]
report = Path("same/report")
if op == "ready":
    status = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
    )
    result = {
        "cwd": shell("pwd"),
        "uid": os.getuid(),
        "gid": os.getgid(),
        "caps": int(status["CapEff"], 16),
        "nnp": int(status["NoNewPrivs"]),
        "seccomp": int(status["Seccomp"]),
        "namespaces": {
            k: os.readlink("/proc/self/ns/" + k) for k in ("pid", "mnt", "net", "ipc")
        },
        "files": os.listdir("."),
        "tmp": os.listdir("/tmp"),
        "interfaces": os.listdir("/sys/class/net"),
        "env": sorted(os.environ),
        "python": sys.version.split()[0],
        "machine": os.uname().machine,
        "limits": {
            k: Path("/sys/fs/cgroup", k).read_text().strip()
            for k in ("cpu.max", "memory.max", "pids.max")
        },
        "socket": Path("/var/run/docker.sock").exists(),
        "load": Path("/proc/loadavg").read_text().strip(),
        "mounts": [
            s
            for s in Path("/proc/mounts").read_text().splitlines()
            if s.split()[1] in ("/work", "/tmp")
        ],
    }
    for path in ("/root-write", "/etc/write"):
        try:
            Path(path).write_text("bad")
        except OSError as exc:
            result[path] = exc.errno
    Path("test").write_text("#!/bin/sh\nexit 0\n")
    Path("test").chmod(0o700)
    try:
        subprocess.run(["./test"], check=True)
    except OSError as exc:
        result["noexec"] = exc.errno
    Path("test").unlink()
elif op == "seed":
    (name,) = args
    shell(
        'umask 077; mkdir same; printf %s "$1" > "same/$1"; printf %s "$1" > "/tmp/$1"',
        name,
    )
    report.write_bytes(name.encode().ljust(65536, b"."))
    result = {
        "bytes": report.stat().st_size,
        "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
    }
elif op == "inspect":
    name, *others = args
    result = {
        "shell": shell('printf "%s:%s" "$PWD" "${SAME_NAME-unset}"'),
        "process_env": [
            s.decode()
            for s in Path("/proc/1/environ").read_bytes().split(b"\0")
            if s.startswith(b"SAME_NAME=")
        ],
        "own": shell('cat "same/$1" "/tmp/$1"', name),
        "head": shell("head -c 16 same/report"),
        "work": sorted(os.listdir("same")),
        "tmp": sorted(os.listdir("/tmp")),
        "reads": {},
    }
    for other in others:
        for path in (
            "same/" + other,
            "/tmp/" + other,
            "../work/same/" + other,
            "/proc/1/root/work/same/" + other,
        ):
            read = subprocess.run(
                ["/bin/sh", "-c", 'cat "$1"', "probe", path],
                capture_output=True,
                check=False,
            )
            result["reads"][path] = [
                read.returncode,
                read.stdout.decode(),
                read.stderr.decode().strip(),
            ]
elif op == "next":
    payload = sys.stdin.buffer.read()
    assert not os.listdir(".") and not os.listdir("/tmp")
    report.parent.mkdir()
    report.write_bytes(payload)
    content = report.read_bytes()
    result = dict(
        step=2,
        head=shell("head -c 16 same/report"),
        files=os.listdir("same"),
        tmp=os.listdir("/tmp"),
        variable=shell('echo "${SAME_NAME-unset}"'),
        sha256=hashlib.sha256(content).hexdigest(),
        bytes=len(content),
        **usage(),
    )
elif op == "dial":
    (host,) = args
    with socket.socket() as sock:
        sock.settimeout(2)
        error = sock.connect_ex((host, 8123))
        if not error:
            sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
        result = {
            "endpoint": host,
            "errno": error,
            "reply": sock.recv(128).decode() if not error else "",
        }
else:
    raise ValueError(op)
print(json.dumps(result))

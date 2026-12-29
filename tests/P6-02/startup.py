"""Create a private, disposable Compose project and record end-to-end readiness."""

import json
import os
import secrets
import shutil
import statistics
import subprocess
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
OUT = ROOT / ".runtime/p6" / os.getenv("P602_RUN", "compose")
SITE = OUT / "site"
BASE = f"http://127.0.0.1:{os.getenv('AET_PORT', '18062')}/aet/"
ARCH = os.getenv("AET_ARCH", "amd64")
DEFAULT_TAG = "p6.0" if ARCH == "amd64" else "p6.0-arm64"
TAG = os.getenv("AET_VERSION", DEFAULT_TAG)


def run(*args, check=True):
    result = subprocess.run(
        args,
        check=False,
        cwd=SITE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode:
        raise RuntimeError(f"{args[0]} failed: {result.stderr[-800:]}")
    return result.stdout.strip()


def compose(*args):
    return run(
        "docker",
        "compose",
        "-p",
        (SITE / "project").read_text(),
        "--profile",
        "secondary",
        *args,
    )


def check(path, expected=200):
    res = httpx.get(BASE + path, trust_env=False, timeout=8)
    assert res.status_code == expected, (path, res.status_code)
    return res.json()


def prepare():
    SITE.mkdir(parents=True, exist_ok=False)
    (SITE / "project").write_text("aet602-" + secrets.token_hex(5))
    for filename in ("configure.sh", "compose.yaml"):
        shutil.copy(ROOT / "deploy/compose" / filename, SITE)
    cmd = (
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "-v",
        f"{SITE}:/site",
        "-w",
        "/site",
        f"aet/app:{TAG}",
        "sh",
        "configure.sh",
    )
    run(*cmd, ARCH)
    key = (SITE / "secrets/setup_key").read_bytes()
    run(*cmd, ARCH)
    assert (SITE / "secrets/setup_key").read_bytes() == key
    env = SITE / ".env"
    env.write_text(
        env.read_text()
        .replace("AET_PORT=8080", "AET_PORT=" + BASE.split(":")[2].split("/")[0])
        .replace("AET_VERSION=" + DEFAULT_TAG, "AET_VERSION=" + TAG)
        .replace("AET_TRACE=0", "AET_TRACE=1")
    )
    config = json.loads(compose("config", "--format", "json"))
    assert all(
        s["pull_policy"] == "never" and "build" not in s
        for s in config["services"].values()
    )
    assert {k for k, v in config["services"].items() if "ports" in v} == {"web"}
    assert {k for k, v in config["services"].items() if "docker.sock" in str(v)} == {
        "worker",
        "worker-secondary",
    }
    assert key.decode() not in str(config)


def sql(query):
    return compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        "-U",
        "aet",
        "-d",
        "aet",
        "-c",
        query,
    )


def launch():
    start = time.perf_counter()
    compose("up", "-d", "--wait", "--wait-timeout", "150", "--pull", "never")
    assert check("readyz") == {"ready": True}
    assert check("api/v1/system/info")["setup_state"] == "required"
    elapsed = round((time.perf_counter() - start) * 1000, 2)
    assert int(sql("select count(distinct pool_id) from deployment_slots")) == 2
    services = [
        json.loads(line) for line in compose("ps", "--format", "json").splitlines()
    ]
    assert len(services) == 7 and all(s["Health"] == "healthy" for s in services)
    return {
        "startup_ms": elapsed,
        "ready": True,
        "pools": 2,
        "services": len(services),
        "migrations": int(sql("select max(version) from schema_migrations")),
    }


if __name__ == "__main__":
    prepare()
    machine = run(
        "docker",
        "info",
        "--format",
        "{{.ServerVersion}} {{.Architecture}} {{.NCPU}} {{.MemTotal}}",
    )
    record = OUT / "startup.jsonl"
    with record.open("x", encoding="utf8") as log:
        print(
            json.dumps(
                {
                    "head": run("git", "rev-parse", "HEAD"),
                    "engine": machine,
                    "arch": ARCH,
                    "baseline": None,
                    "image": TAG,
                    "warmup": launch(),
                }
            ),
            file=log,
            flush=True,
        )
        samples = []
        for i in range(5):
            compose("down")
            result = launch()
            print(json.dumps(result), file=log, flush=True)
            samples.append(result["startup_ms"])
        print("startup ms", min(samples), statistics.median(samples), max(samples))

"""Smoke the installed init entry point and deployment-wide admission fence."""

import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P6-02"))
import startup


def check():
    schema = startup.launch()["migrations"]
    assert schema == len(list((ROOT / "db/migrations").glob("*.sql")))
    setup = {
        "email": "upgrade@example.test",
        "password": "Local7" + secrets.token_hex(16),
        "setup_key": (startup.SITE / "secrets/setup_key").read_text(),
    }
    owner = (
        httpx.post(
            startup.BASE + "api/v1/auth/setup",
            json=setup,
            headers={"X-Requested-With": "aet-web"},
            trust_env=False,
        )
        .raise_for_status()
        .json()
    )
    workspace = owner["workspace_id"]
    project = (startup.SITE / "project").read_text()
    env = os.environ | {"COMPOSE_PROJECT_NAME": project}
    shell = os.getenv("AET_SH", "sh")

    def release(action):
        start = perf_counter()
        result = subprocess.run(
            [shell, "release.sh", action],
            cwd=startup.SITE,
            env=env,
            capture_output=True,
            check=True,
            text=True,
        )
        elapsed = round(1000 * (perf_counter() - start), 2)
        status = json.loads(result.stdout.splitlines()[0])
        assert status["accepting"] is (action == "resume") and status["leases"] == 0
        return elapsed

    def cli(action, expect=0):
        args = [] if action == "inventory" else ["--workspace", workspace]
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                project,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "init",
                "python",
                "-m",
                "ops.migrations",
                action,
                *args,
            ],
            cwd=startup.SITE,
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == expect, (action, result.stderr)
        return json.loads(result.stdout)

    assert cli("apply", expect=1)["error"] == "drain_required"
    elapsed = []
    for _ in range(5):
        elapsed.append(release("drain"))
        release("resume")
    release("drain")
    before = cli("inventory")
    assert cli("apply")["status"] == "applied"
    assert cli("apply")["status"] == "unchanged"
    assert cli("rollback")["status"] == "rolled_back"
    assert cli("inventory") == before
    release("resume")
    assert startup.check("readyz")["ready"]
    print(
        json.dumps(
            {
                "case": "X50-compose",
                "image": startup.TAG,
                "arch": startup.ARCH,
                "schema": schema,
                "drain_ms": elapsed,
                "median_ms": median(elapsed),
                "duplicate_changes": 0,
                "open_rejected": True,
                "rollback_verified": True,
                "pools": 2,
            }
        )
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions required")
    with TemporaryDirectory() as temp:
        startup.SITE = Path(temp) / "site"
        startup.prepare()
        shutil.copy(startup.ROOT / "ops/production/release.sh", startup.SITE)
        try:
            check()
        finally:
            startup.compose("down", "--volumes")

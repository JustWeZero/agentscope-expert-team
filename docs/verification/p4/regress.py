"""Replay isolated integration scripts, saving only exit status and timing in shared evidence."""

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
CASES = (
    "tests/P1-22/protocol.py",
    "tests/P1-22/integration.py",
    "tests/P1-22/integration.py --drift",
    "tests/P1-22/integration.py --lazy",
    "tests/P2-01/options.py",
    "tests/P2-14/server/scopes.py",
    "tests/P2-14/server/lifecycle.py",
    "tests/P2-14/web/management.py",
    "tests/e2e/p2/authority.py",
    "tests/e2e/p2/member.py",
    "tests/P3-02/server/children.py",
    "tests/P3-05/barriers.py",
    "tests/P3-06/modes.py",
    "tests/P3-09/operations/api.py",
    "tests/P3-09/operations/faults.py",
    "tests/P3-10/inherit/verify_pending.py",
    "tests/e2e/p3/warehouses.py",
)


def run(command):
    args = command.split()
    if args[0] in {"tests/e2e/p2/member.py", "tests/P2-14/web/management.py"}:
        args.append(uuid4().hex)
    stamp = datetime.now(UTC).isoformat()
    start = monotonic()
    output = folder / (command.replace("/", "_").replace(" ", "_") + ".log")
    with output.open("wb") as log:
        child = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", *args], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            env=dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUTF8="1", OPENBLAS_NUM_THREADS="1",
                     AET_WEB_DIST=str(ROOT / "web/dist")),
        )
    body = output.read_text("utf8", errors="replace")
    return dict(test=command, head=head, utc=stamp, exit=child.returncode,
                elapsed_s=round(monotonic()-start, 3),
                schemas=sorted(set(re.findall(r'"last": "(\d{4}_\w+\.sql)"', body))))


if __name__ == "__main__":
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    folder = ROOT / ".runtime" / ("p4-regression-" + uuid4().hex)
    folder.mkdir(parents=True)
    failed = False
    with ThreadPoolExecutor(2) as pool:
        for result in pool.map(run, sys.argv[1:] or CASES):
            print(json.dumps(result), flush=True)
            failed |= result["exit"] != 0
    sys.exit(int(failed))

"""Alternate the unchanged P1-16 login workload on two built, offline checkouts."""

import json
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from statistics import median

from support import HERE, lab
from paired import start, until


def measure(base, name):
    assert subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=base, text=True
    ).startswith("51d5757")
    output = HERE / ".runtime"
    output.mkdir(exist_ok=True)
    roots = base, lab.ROOT
    with ExitStack() as stack:
        workers = [start(stack, root, name) for root in roots]
        for worker in workers:
            until(worker, "workload")
        for trial in range(5):
            for worker in workers:
                worker.stdin.write("next\n")
                worker.stdin.flush()
                until(worker, "browser_logout")
            print("pair", trial + 1, flush=True)
        for worker in workers:
            worker.stdin.write("next\n")
            worker.stdin.flush()
            until(worker, "PASS")
            assert worker.wait(15) == 0

    for root, side in zip(roots, ["base", "candidate"]):
        path = output / f"{name}-{side}.jsonl"
        shutil.copyfile(root / "tests/P1-16/.runtime" / f"{name}.jsonl", path)
        rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        requests = {r["request_id"]: r for r in rows if r["case"] == "http"}
        samples = [r for r in rows if r["case"] == "browser_sample"]
        assert len(samples) == 5 and rows[-1]["case"] == "PASS"
        for sample in samples:
            request = requests[sample["login"]["request_id"]]
            assert request["path"] == "/api/v1/auth/login" and request["status"] == 200
            sample["server_ms"] = request["ms"]
        for key in ("first_open_ms", "login_ms", "login_response_ms", "server_ms", "reopen_ms"):
            values = [r[key] for r in samples]
            print(side, key, *(round(f(values), 1) for f in [median, min, max]))
        print(side, next(r for r in rows if r["case"] == "probe"))


if __name__ == "__main__":
    measure(Path(sys.argv[1]).resolve(), sys.argv[2])

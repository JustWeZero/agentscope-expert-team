"""Alternate P1-07 login samples on two local production builds."""

import json
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def start(stack, root, name):
    return stack.enter_context(subprocess.Popen(
        [sys.executable, "-u", "tests/P1-16/login.py", name, "--paired"],
        cwd=root, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ))


def until(worker, target):
    for line in worker.stdout:
        if line.startswith(target):
            return
    raise RuntimeError(f"worker stopped before {target}")


def compare(base, name):
    assert base != ROOT and (base / "web/dist/index.html").is_file()
    assert subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=base, text=True
    ).startswith("d6bb697")
    suite = base / "tests/P1-16"
    suite.mkdir(exist_ok=True)
    for script in ("lab.py", "login.py"):
        shutil.copyfile(HERE / script, suite / script)
    with ExitStack() as stack:
        workers = [start(stack, base, name), start(stack, ROOT, name)]
        for worker in workers:
            until(worker, "workload")
        for n in range(5):
            for worker in workers:
                worker.stdin.write("next\n")
                worker.stdin.flush()
                until(worker, "browser_logout")
            print("pair", n + 1)
        for worker in workers:
            worker.stdin.write("next\n")
            worker.stdin.flush()
            until(worker, "PASS")
            assert worker.wait(15) == 0
    result = HERE / ".runtime" / f"{name}.jsonl"
    control = result.with_name(f"{name}-baseline.jsonl")
    shutil.copyfile(suite / ".runtime" / result.name, control)
    for path in (control, result):
        rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        print(path.name, {r["metric"]: round(r["median"], 1)
                          for r in rows if r["case"] == "browser_summary"})


if __name__ == "__main__":
    assert __debug__
    compare(Path(sys.argv[1]).resolve(), sys.argv[2])

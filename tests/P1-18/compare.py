"""Interleave samples on two disposable PostgreSQL instances and production builds."""

import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def start(stack, root, name, *options):
    return stack.enter_context(subprocess.Popen(
        [sys.executable, "-u", "tests/P1-18/workload.py", name, "--paired", *options],
        cwd=root, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ))


def until(worker, marker):
    for line in worker.stdout:
        if line.strip() == marker:
            return
    raise RuntimeError(f"worker exited before {marker}")


def compare(base, name):
    assert base != ROOT and (base / "web/dist/index.html").is_file()
    assert subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=base, text=True
    ).startswith("51d5757")
    suite = base / "tests/P1-18"
    suite.mkdir(exist_ok=True)
    shutil.copyfile(HERE / "workload.py", suite / "workload.py")
    with ExitStack() as stack:
        workers = [start(stack, base, name), start(stack, ROOT, name, "--candidate")]
        for worker in workers:
            until(worker, "ready")
        for n in range(15):
            order = workers if n % 2 == 0 else workers[::-1]
            for _ in range(11):
                for worker in order:
                    worker.stdin.write("next\n")
                    worker.stdin.flush()
                    until(worker, "sample")
            for worker in workers:
                until(worker, "round_done")
            print("pair", n + 1, flush=True)
        for worker in workers:
            print(worker.stdout.read())
            assert worker.wait(15) == 0
    shutil.copyfile(suite / ".runtime" / f"{name}.jsonl", HERE / ".runtime" / f"{name}-base.jsonl")


if __name__ == "__main__":
    assert __debug__
    compare(Path(sys.argv[1]).resolve(), sys.argv[2])

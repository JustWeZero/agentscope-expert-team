"""Replay previous suites in a disposable copy, preserving existing local runs."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def main():
    assert __debug__
    out = HERE / ".runtime" / datetime.now(UTC).strftime("regression-%Y%m%dT%H%M%S%f")
    out.mkdir(parents=True)
    print(out, flush=True)
    with TemporaryDirectory(dir=out) as temp:
        base = Path(temp)
        for folder in [
            "app",
            "contracts",
            "db",
            "docs/design",
            "web/src",
            "web/dist",
            "tests/P1-06",
            "tests/P1-07",
            "tests/P1-08",
            "tests/P1-09",
        ]:
            shutil.copytree(
                Path(os.environ["AET_WEB_DIST"])
                if folder == "web/dist" and "AET_WEB_DIST" in os.environ
                else ROOT / folder,
                base / folder,
                ignore=shutil.ignore_patterns(".runtime", "__pycache__", "*.log"),
            )
        for path in [
            "uv.lock",
            "web/index.html",
            "web/package-lock.json",
            "tests/P1-04/cluster.py",
        ]:
            (base / path).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / path, base / path)
        package = "tests/P1-04/.runtime/package/native"
        shutil.copytree(ROOT / package, base / package)
        for task, report in [
            (6, "replay.jsonl"),
            (7, "evidence.jsonl"),
            (8, "*.jsonl"),
            (9, "*.jsonl"),
        ]:
            folder = f"tests/P1-{task:02d}"
            cmd = [sys.executable, folder + "/run.py"]
            if task == 9:
                cmd.append("--native")
            result = subprocess.run(
                cmd, check=False, cwd=base, stdout=subprocess.DEVNULL, timeout=240
            )
            (path,) = (base / folder / ".runtime").glob(report)
            rows = path.read_text("utf8").splitlines()
            last = json.loads(rows[-1])
            assert (
                result.returncode == 0 and last["case"] == "PASS" and last["shutdown"]
            ), (task, last.get("case"))
            target = out / f"P1-{task:02d}.jsonl"
            shutil.copyfile(path, target)
            summary = {
                "task": folder,
                "args": cmd[1:],
                "exit": result.returncode,
                "lines": len(rows),
                "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                "first": json.loads(rows[0]),
                "last": last,
            }
            with (out / "regression.jsonl").open(
                "a", encoding="utf8", newline="\n"
            ) as log:
                print(json.dumps(summary, ensure_ascii=False), file=log)
            print(folder, len(rows), last, flush=True)


if __name__ == "__main__":
    main()

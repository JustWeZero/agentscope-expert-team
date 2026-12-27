"""Alternate identical follow-ups on isolated source trees. Write sanitized JSONL to stdout."""

import argparse
import json
import platform
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PATCH = HERE / "perf-before.patch"


def sources(root):
    return {
        p.relative_to(root).as_posix(): p.read_text("utf8")
        for folder in ("app", "contracts", "db")
        for p in (root / folder).rglob("*")
        if p.suffix in (".py", ".sql")
    }


def digest(root):
    return sha256(json.dumps(sources(root), sort_keys=True).encode()).hexdigest()


def reconstruct(directory):
    # The original P1-14 inverse patch applies to the P1-15a tree.
    from b.perf_b import restore

    restore(directory)
    for name, content in sources(directory).items():
        if name == "db/migrations/0013_requests.sql":
            (directory / name).unlink()
            continue
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf8", newline="\n")
    subprocess.run(["git", "apply", "--unidiff-zero", PATCH], cwd=directory, check=True)
    return directory


def emit(case, **data):
    print(
        json.dumps({"utc": datetime.now(UTC).isoformat(), "case": case, **data}),
        flush=True,
    )


@contextmanager
def worker(side, path):
    with subprocess.Popen(
        [sys.executable, "-I", HERE / "perf_case.py", path, side],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        with process.stdin:
            settings = json.loads(process.stdout.readline())
            emit("database", side=side, **settings)
            yield process
        if process.wait():
            raise RuntimeError(f"{side} failed during shutdown")


def summarize(samples):
    totals = {}
    for field in (
        "first_request",
        "summary_request",
        "answer_request",
        "summary",
        "summary_with_event",
        "initial",
        "snapshot",
        "follow",
    ):
        values = [x["ms"][field] for x in samples]
        totals[field] = {
            "min": min(values),
            "median": median(values),
            "max": max(values),
        }
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline", type=Path, help="P1-14 or P1-15a source directory"
    )
    parser.add_argument("--warmups", type=int, default=12)
    parser.add_argument("--runs", type=int, default=15)
    parser.add_argument("--cpu-mask", type=lambda value: int(value, 0))
    args = parser.parse_args()
    if args.cpu_mask:
        # Limit only this disposable benchmark process and its children.
        import ctypes

        kernel = ctypes.windll.kernel32
        if not kernel.SetProcessAffinityMask(
            ctypes.c_void_p(-1), ctypes.c_size_t(args.cpu_mask)
        ):
            raise ctypes.WinError()
    with ExitStack() as stack:
        baseline = args.baseline or reconstruct(
            Path(stack.enter_context(TemporaryDirectory()))
        )
        roots = {"before": baseline.resolve(), "after": ROOT}
        hashes = {key: digest(path) for key, path in roots.items()}
        host = subprocess.check_output(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Processor | Select-Object Name,NumberOfLogicalProcessors,LoadPercentage | ConvertTo-Json -Compress",
            ],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        emit(
            "environment",
            os=platform.platform(),
            python=platform.python_version(),
            packages={k: version(k) for k in ("psycopg", "httpx", "agentscope")},
            host=json.loads(host),
            concurrency=1,
            cpu_mask=args.cpu_mask,
            order="AB/BA",
            warmups=args.warmups,
            runs=args.runs,
            source_lf_sha256=hashes,
            fixture_lf_sha256={
                p.name: sha256(p.read_text("utf8").encode()).hexdigest()
                for p in (
                    Path(__file__),
                    HERE / "perf_case.py",
                    HERE.parent / "P1-04/cluster.py",
                    HERE.parent / "P1-13/compat/peer.py",
                )
            },
        )
        workers = {
            key: stack.enter_context(worker(key, path)) for key, path in roots.items()
        }
        samples = {side: [] for side in workers}
        prompts = set()
        for phase, count in (
            ("warmup", args.warmups),
            ("profile", 1),
            ("measure", args.runs),
        ):
            for pair in range(1, count + 1):
                for side in workers if pair % 2 else reversed(workers):
                    process = workers[side]
                    print(phase, file=process.stdin, flush=True)
                    row = json.loads(process.stdout.readline())
                    emit(phase, side=side, pair=pair, **row)
                    if row["errors"]:
                        raise RuntimeError(f"{side} failed in {phase} {pair}")
                    prompts.add(row["messages_sha256"])
                    if len(prompts) != 1:
                        raise RuntimeError("provider inputs differ")
                    if phase == "measure":
                        samples[side].append(row)
        if hashes != {key: digest(path) for key, path in roots.items()}:
            raise RuntimeError("source changed during measurement")
    for side, rows in samples.items():
        counts = {
            key: sum(row[key] for row in rows) for key in ("posts", "rows", "errors")
        }
        emit("summary", side=side, runs=len(rows), ms=summarize(rows), **counts)


if __name__ == "__main__":
    main()

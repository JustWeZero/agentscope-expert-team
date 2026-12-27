"""Same authenticated HTTP workload before and after session recovery."""

import hashlib
import json
import sys
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from time import perf_counter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parents[1] / "P1-18"))
import workload

workload.OUT = HERE / ".runtime"


@contextmanager
def environment(name):
    with workload.environment(name) as data:
        data[-1](
            "scripts",
            paths={
                str(p.relative_to(ROOT).as_posix()): hashlib.sha256(
                    p.read_bytes().replace(b"\r\n", b"\n")
                ).hexdigest()
                for d in (
                    HERE,
                    ROOT / "app/tasks",
                    ROOT / "app/events",
                    ROOT / "contracts/tasks",
                )
                for p in sorted(d.glob("*.py"))
            },
        )
        yield data


def measure(name):
    samples = defaultdict(list)
    with environment(name) as (_, _, user, _, emit):
        for i in range(5):
            for path in (
                "conversations",
                "tasks/1",
                "tasks/1/events",
                "tasks/1/stream",
            ):
                start = perf_counter()
                with user.stream("GET", path) as response:
                    assert response.status_code == 200
                    if path.endswith("stream"):
                        line = next(
                            line
                            for line in response.iter_lines()
                            if line.startswith("data: ")
                        )
                        assert json.loads(line[6:])["kind"] == "task.submitted"
                    else:
                        assert response.read()
                    elapsed = 1000 * (perf_counter() - start)
                    samples[path].append(elapsed)
                    emit("sample", path=path, iteration=i, ms=elapsed)
        emit(
            "summary",
            minimum_median_maximum_ms={
                path: [round(f(times), 3) for f in (min, median, max)]
                for path, times in samples.items()
            },
        )


if __name__ == "__main__":
    measure(sys.argv[1])

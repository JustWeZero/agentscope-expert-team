"""Time the same owner requests before and after adding external operations."""

import json
import platform
import runpy
import subprocess
import sys
from pathlib import Path
from statistics import median
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[2]
api = runpy.run_path(str(ROOT / "tests/P3-09/operations/api.py"))
expect = api["expect"]


def sample():
    samples = {"get": [], "stop": []}
    with api["fixture"]() as (_, owner, member, _):
        route = api["Connection"](api["SCOPE"], api["uuid4"](), "fixture", "local-test", "deterministic")
        expert = api["publish"](
            owner, api["SCOPE"], api["Broker"]("deterministic", [(route, None)]), route, context_limit=8192
        )
        root = expect(api["submit"](member, expert))["root_id"]
        for i in range(8):
            ref = api["pending"](owner, int(root))
            operation, = owner.execute(
                "SELECT operation_id FROM operation WHERE query_ref=%s", (ref,)
            ).fetchone()
            url = f"{api['BASE']}/tasks/{root}/operations/{operation}"
            start = perf_counter_ns()
            before = expect(member.get(url))
            middle = perf_counter_ns()
            after = expect(member.post(url + "/stop", json={}))
            end = perf_counter_ns()
            assert before["query_ref"] == ref and before["observation"] == "unknown"
            assert before["tracking"] != "stopped" and after == before | {"tracking": "stopped"}
            if i:
                samples["get"].append(round((middle - start) / 1e6, 3))
                samples["stop"].append(round((end - middle) / 1e6, 3))
        assert owner.execute(
            "SELECT count(*) FROM operation WHERE observation='unknown' AND tracking='stopped'"
        ).fetchone() == (8,)
    print(json.dumps({
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "case": "G02 owner API, TestClient, isolated PostgreSQL, no MCP service",
        "os": platform.system(), "python": platform.python_version(), "concurrency": 1,
        "warmup": 1, "samples_ms": samples, "median_ms": {k: median(v) for k, v in samples.items()},
        "stopped_including_warmup": 8, "request_failures": 0,
    }))


if __name__ == "__main__":
    sample()

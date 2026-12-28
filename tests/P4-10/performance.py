import os
import secrets
import subprocess
import sys
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P4-02"))
from verify import check, credentials, environment, lab, record, root, spec, targets, warehouse, write


def timed(api, peer, shared, draft, operation):
    before = len(peer.events())
    path = f'{root(shared)}/{draft["id"]}/{operation}'
    query = dict(tool="stock_agent", arguments={"date": "2026-12-01"})
    headers = {"If-Match": f'"draft:{draft["id"]}:{draft["revision"]}"', "Idempotency-Key": uuid4().hex}
    start = perf_counter()
    response = api.post(path, json=query if operation == "trial" else {}, headers=headers)
    elapsed = round((perf_counter() - start) * 1000, 3)
    reply = check(response, 200).json()
    events = peer.events()[before:]
    methods = [event["method"] for event in events]
    expected = ["initialize", "notifications/initialized", "tools/list"]
    if operation == "trial":
        expected.append("tools/call")
        assert reply["result"]["quantity"] == 12 and events[-1]["arguments"] == query["arguments"]
    else:
        assert reply["verified"] and reply["report"]["subject"] == peer.subject
        draft = reply
    assert methods == expected and not any(event["posted"] for event in events)
    record("G09-request", action=operation, shared=shared, ms=elapsed, status=200,
           request_id=response.headers["x-request-id"], methods=methods, submitted=0,
           service_ms=round(sum(row["handling_ns"] for row in events) / 1e6, 3),
           peer_span_ms=round((events[-1]["received_ns"] + events[-1]["handling_ns"] -
                               events[0]["received_ns"]) / 1e6, 3))
    return draft, elapsed


def run(personal):
    with (
        warehouse() as peer, targets(peer), patch.dict(os.environ, AET_MASTER_KEY=secrets.token_hex(32)),
        environment() as (url, _, key), lab.client(url) as api,
    ):
        info = check(api.post("auth/setup", json=credentials("owner") | {"setup_key": key}), 201).json()
        public = next(w["workspace_id"] for w in info["workspaces"] if w["kind"] == "public")
        check(api.post("auth/workspace", json={"workspace_id": public}), 200)
        record("configuration", head=subprocess.check_output(["git","rev-parse","HEAD"], text=True).strip(),
               version=sys.version.split()[0], concurrency=1)
        modes = [False] if personal else [False, True]
        drafts = {s: write(api, root(s), spec(peer), status=201) for s in modes}
        for op in ("detect", "trial"):
            results = {s: [] for s in modes}
            for index in range(6):
                for s in modes if index % 2 == 0 else reversed(modes):
                    drafts[s], ms = timed(api, peer, s, drafts[s], op)
                    results[s].append(ms)
            for s, (first, *samples) in results.items():
                record("G09-summary", action=op, shared=s, first_ms=first, samples_ms=samples,
                       median_ms=median(samples), range_ms=[min(samples), max(samples)])


if __name__ == "__main__":
    run("--personal" in sys.argv)

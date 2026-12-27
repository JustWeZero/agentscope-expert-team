"""Run from the project root with the locked interpreter. No application imports."""

import asyncio
import hashlib
import json
import multiprocessing as mp
import os
import platform
import statistics
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REPEATS = 5
PATHS = ("state", "ledger")


def now():
    return datetime.now(UTC).isoformat()


def hashes():
    files = (HERE / "run.py", HERE / "probe.py", ROOT / "pyproject.toml", ROOT / "uv.lock")
    return {p.name: hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest() for p in files}


def child(pipe, args):
    sys.path.insert(0, str(HERE))
    import probe

    payload = asyncio.run(probe.run(*args))
    pipe.send(dict(pid=os.getpid(), utc=now(), **payload))
    pipe.recv()


def launch(stage, path, folder, rid):
    ctx = mp.get_context("spawn")
    parent, other = ctx.Pipe()
    proc = ctx.Process(target=child, args=(other, (stage, path, folder, rid)))
    launched = perf_counter_ns()
    proc.start()
    other.close()
    kill = stage not in ("initial", "leftover", "Q")
    try:
        if not parent.poll(60):
            raise TimeoutError(stage)
        data = parent.recv()
        assert proc.is_alive() and data["pid"] == proc.pid
        if kill:
            proc.kill()
        else:
            parent.send("done")
        proc.join(15)
        assert not proc.is_alive() and (proc.exitcode != 0) == kill
        return dict(
            stage=stage,
            path=path,
            launched_ns=launched,
            killed=kill,
            exitcode=proc.exitcode,
            joined=now(),
            **data,
        )
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        parent.close()
        proc.close()


def audit(events, done):
    issued = []
    starts = []
    for row in events:
        e = row["event"]
        if e["type"] == "REQUIRE_EXTERNAL_EXECUTION":
            issued.extend(b["id"] for b in e["tool_calls"])
        if e["type"] == "TOOL_CALL_START":
            starts.append(e["tool_call_id"])
    return {"issued": issued, "starts": starts, "repeated": sum(k in done for k in issued)}


def measure(row):
    if "controls" in row:
        for c in row["controls"]:
            counts = audit(c["events"], [k for k, _ in c["prior"]["results"]])
            assert not counts["issued"] and not counts["starts"], counts
            assert c["expected"] == c["actual"]
        return {"repeated": 0, "cases": len(row["controls"])}
    counts = audit(row["events"], row["prior"])
    if row["stage"] == "seed":
        assert counts["issued"] == counts["starts"] == ["A", "B", "Q"]
        return counts
    assert not counts["issued"] and not counts["starts"], counts
    (progress,) = [x for x in row["events"] if x["event"]["type"] == "TOOL_RESULT_END"]
    assert progress["event"]["tool_call_id"] == row["stage"]
    assert progress["event"]["state"] == "success"
    assert row["start_ns"] <= row["loaded_ns"] <= progress["at_ns"] <= row["end_ns"] <= row["saved_ns"]
    replies = [x["event"] for x in row["events"] if x["event"]["type"] == "REPLY_END"]
    if row["stage"] == "Q":
        assert len(replies) == 1 and replies[0]["finished_reason"] == "completed"
    else:
        assert not replies
    return dict(
        **counts,
        read=sum(v["bytes"] for v in row["reads"].values()),
        written=sum(v["bytes"] for v in row["writes"].values()),
        cold_ms=(row["start_ns"] - row["launched_ns"]) / 1e6,
        saved_ms=(row["saved_ns"] - row["start_ns"]) / 1e6,
        recovery_ms=(progress["at_ns"] - row["start_ns"]) / 1e6,
    )


def verify(rows):
    assert rows[0]["sha256_lf"] == hashes() and rows[0]["agentscope"] == "2.0.13"
    assert len(rows) == 1 + 7 * REPEATS + 2
    samples = {(p, s): [] for p in PATHS for s in "BAQ"}
    cases = kills = repeated = 0
    seen = set()
    for i in range(REPEATS):
        group = [r for r in rows[1:] if r["sample"] == i]
        seed = group[0]
        assert seed["stage"] == "seed" and seed["reply_id"] not in seen
        seen.add(seed["reply_id"])
        assert len(group) == (9 if i == 0 else 7)
        last = dict.fromkeys(PATHS, seed)
        for row in group:
            metrics = measure(row)
            assert row["metrics"] == metrics
            repeated += metrics["repeated"]
            cases += metrics.get("cases", 0)
            path, stage = row["path"], row["stage"]
            assert row["killed"] == (row["exitcode"] != 0) == (stage in ("seed", "B", "A"))
            kills += int(row["killed"])
            if "controls" in row:
                assert row["prior"]["pending"] == (["Q"] if stage == "leftover" else ["A", "B", "Q"])
                src = (
                    seed
                    if stage == "initial"
                    else next(r for r in group if r["path"] == "ledger" and r["stage"] == "A")
                )
                assert (
                    row["reads"] == src["writes"] and row["pid"] != src["pid"] and src["joined"] <= row["utc"]
                )
                continue
            assert row["reply_id"] == seed["reply_id"]
            for k, file in row["writes"].items():
                data = json.dumps(
                    row[k], ensure_ascii=False, **({"separators": (",", ":")} if k == "state" else {})
                ).encode()
                assert file == {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            assert all(
                x["event"].get("reply_id", seed["reply_id"]) == seed["reply_id"] for x in row["events"]
            )
            assert row["roundtrip"]["after"]["session_id"] == seed["state"]["session_id"]
            if stage == "seed":
                continue
            previous = last[path]
            assert previous["pid"] != row["pid"] and previous["killed"]
            assert previous["joined"] <= row["utc"]
            assert previous["expected_done"] == row["prior"] and row["expected_done"] == row["prior"] + stage
            assert row["reads"] == {
                k: v for k, v in previous["writes"].items() if path == "ledger" or k == "state"
            }
            assert row["roundtrip"]["after"]["pending"] == {"B": ["A", "Q"], "A": ["Q"], "Q": []}[stage]
            assert [k for k, _ in row["roundtrip"]["after"]["results"]] == list(row["expected_done"])
            samples[path, stage].append(metrics)
            last[path] = row
    assert all(len(v) == REPEATS for v in samples.values()) and cases == 32 and repeated == 0
    stats = {}
    for (path, stage), samples_for_stage in samples.items():
        stats[path + "-" + stage] = {}
        for key in ("recovery_ms", "cold_ms", "saved_ms", "read", "written"):
            values = [v[key] for v in samples_for_stage]
            stats[path + "-" + stage][key] = [min(values), statistics.median(values), max(values)]
    return {
        "result": "pass",
        "kills": kills,
        "cases": cases,
        "recoveries": 6 * REPEATS,
        "repeated": repeated,
        "stats": stats,
    }


def record(f, obj):
    print(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), file=f, flush=True)
    os.fsync(f.fileno())


def main():
    if not __debug__ or not sys.flags.isolated:
        raise SystemExit("Run with -I and assertions enabled")
    if len(sys.argv) == 2:
        *rows, saved = map(json.loads, Path(sys.argv[1]).read_text(encoding="utf8").splitlines())
        summary = verify(rows)
        assert saved == summary
        print(json.dumps(summary, indent=2))
        return
    assert sys.version_info[:2] == (3, 12) and version("agentscope") == "2.0.13"
    header = {
        "utc": now(),
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "command": "python -I -B -X utf8 tests/P1-01/run.py",
        "platform": platform.platform(),
        "python": platform.python_version(),
        "agentscope": version("agentscope"),
        "pydantic": version("pydantic"),
        "sha256_lf": hashes(),
        "repeats": REPEATS,
        "actor": "synthetic user-1, lookup-peer",
        "baseline": None,
    }
    work = ROOT / ".runtime" / "p101"
    work.mkdir(exist_ok=True, parents=True)
    output = work / (datetime.now(UTC).strftime("%Y%m%dT%H%M%S-%f") + ".jsonl")
    print(output, flush=True)
    with output.open("x", encoding="utf8", newline="\n") as f, tempfile.TemporaryDirectory(dir=work) as tmp:
        record(f, header)
        original = Path.cwd()
        env = {
            k: os.environ[k]
            for k in ("SystemRoot", "WINDIR", "PATH", "COMSPEC", "SYSTEMDRIVE")
            if k in os.environ
        }
        os.environ.clear()
        os.environ.update(env)
        os.environ.update(
            dict.fromkeys(["HOME", "USERPROFILE", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA"], tmp)
        )
        os.chdir(tmp)
        try:
            for i in range(REPEATS):
                folder = Path(tmp) / str(i)
                folder.mkdir()
                rid = None
                stages = [("seed", "both")]
                stages.extend((s, p) for s in "BAQ" for p in (PATHS if i % 2 == 0 else PATHS[::-1]))
                if i == 0:
                    stages.extend([("initial", "ledger"), ("leftover", "ledger")])
                for stage, path in stages:
                    row = launch(stage, path, folder, rid)
                    if stage == "seed":
                        rid = row["reply_id"]
                    row["sample"] = i
                    try:
                        row["metrics"] = measure(row)
                    except AssertionError:
                        record(f, row)
                        raise
                    record(f, row)
                    print(i, stage, path, row["metrics"], flush=True)
        finally:
            os.chdir(original)
        summary = verify([json.loads(line) for line in output.read_text(encoding="utf8").splitlines()])
        record(f, summary)
        print(summary)


if __name__ == "__main__":
    main()

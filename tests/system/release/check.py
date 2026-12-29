"""Check traceability and local evidence. This cannot sign off a field installation."""

import argparse
import json
import re
from collections import Counter
from hashlib import file_digest
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[3]


def indexes():
    source = (ROOT / "03-Parity.md").read_text("utf8")
    report = (ROOT / "docs/verification/P6-regression.md").read_text("utf8")
    for pattern in (r"^\| ([GX]\d{2}) \|", r"^\| (\d{2} \| [GX]\d{2}-\d{2}) \|"):
        expected = set(re.findall(pattern, source, re.MULTILINE)) - {"G04"}
        actual = Counter(re.findall(pattern, report, re.MULTILINE))
        assert expected and actual == Counter(expected), (
            expected - actual.keys(),
            actual,
        )
        print("Indexed", len(expected))


def records(path):
    return [
        json.loads(line)
        for line in path.read_text("utf8").splitlines()
        if line.startswith("{")
    ]


def local(directory):
    cases = Path(__file__).with_name("commands.txt").read_text("utf8").splitlines()
    index = records(directory / "regression/index.jsonl")
    passed = [s["test"] for s in index if s["exit"] == 0]
    assert cases and Counter(cases) == Counter(passed)
    for row in index:
        path = directory / "regression" / row["log"]
        assert path.is_file(), path
        if row["exit"]:
            print("Outstanding external run", row["test"])
    print("Local regression commands", len(passed))
    for target in ("windows-amd64", "kylin-amd64", "kylin-arm64"):
        media = directory / "dist" / target
        sums = media / "SHA256SUMS"
        checked = set()
        for line in sums.read_text("ascii").splitlines():
            expected, name = line.split("  ", 1)
            path = (media / name).resolve()
            assert path.is_relative_to(media.resolve()) and name not in checked
            with path.open("rb") as stream:
                assert file_digest(stream, "sha256").hexdigest() == expected, name
            checked.add(name)
        assert checked == {
            p.relative_to(media).as_posix()
            for p in media.rglob("*")
            if p.is_file() and p != sums
        }
        assert len([p for p in checked if p.endswith(".tar")]) == 5
        for name in ("index.html", "openapi.json"):
            assert (media / "api" / name).read_bytes() == (
                directory / "api" / f"ship-{target.split('-')[-1]}" / name
            ).read_bytes()
        print("Media", target, len(checked))
    for arch in ("amd64", "arm64"):
        samples = records(directory / f"ship-imports-{arch}.jsonl")
        assert [s["run"] for s in samples[:-1]] == list(range(1, 6))
        assert all(s["pulls"] == 0 and s["verified"] == 5 for s in samples[:-1])
    assert [s["loaded"] for s in records(directory / "ship-resume.jsonl")] == [2, 3, 0]
    assert records(directory / "api/browser-ship.log")[-1]["external"] == 0
    status = json.loads((directory / "review/acceptance.json").read_text("utf8"))
    assert status["roles"] == {"owner": 200, "admin": 200, "member": 403}
    assert status["recovered"] and not status["leaked_markers"]
    assert status["attempts_blocked"] == status["attempts_healthy"]
    assert status["attempts_healthy"] != status["attempts_before"]
    clients = [
        s
        for s in records(directory / "ship-clients.log")
        if s.get("case") == "X49-client"
    ]
    assert {s["client"] for s in clients} == {
        "workflow.py",
        "workflow.mjs",
        "workflow.sh",
    }
    for s in clients:
        assert (
            s["submit_receipts"] == 1 and s["children"] == 2 and s["state"] == "partial"
        )
        assert s["stale_reply"] == 409 and s["other_account"] == 404
    (migration,) = (
        s
        for s in records(directory / "upgrade/verified.log")
        if s.get("case") == "X50-rollback"
    )
    assert migration["duplicates"] == migration["lost_operations"] == 0
    recovery = records(directory / "continuation/results.jsonl")
    backups = {s["sample"]: s["index"] for s in recovery if s["case"] == "backup"}
    resumed = [s for s in recovery if s["case"] == "X51-resumed"]
    assert resumed
    for s in resumed:
        (restore,) = (
            r for r in recovery if r["case"] == "restore" and r["sample"] == s["sample"]
        )
        assert restore["missing_rejected"] and restore["index"] == backups[s["sample"]]
        assert (
            s["answer_matches"]
            and s["model_posts"] == 2
            and s["finals"] == s["tool_calls"] == 1
        )
        assert s["repeated_tool_calls"] == 0
    timings = [
        release(records(directory / "inflight" / run / "evidence.jsonl"))
        for run in ("integrated", "ship1", "ship2")
    ]
    for action in ("drain", "roll", "rollback"):
        elapsed = [t[action] for t in timings]
        print(action, elapsed, "median ms", median(elapsed))
    site = directory / "p6restored"
    assert (site / "restored.json").read_bytes() == (
        site / "after-drain.json"
    ).read_bytes()
    checks = [
        s
        for s in records(directory / "documents/final.jsonl")
        if s["event"] == "verified"
    ]
    assert {s["case"] for s in checks} == {"same", "changed", "unknown", "conflict"}
    assert all(s["calls"] == s["chat_posts"] for s in checks)
    print("Local evidence checked. Field acceptance outstanding.")


def release(runs):
    (closed,) = (r for r in runs if r["stage"] == "closed")
    assert closed["tasks"] == closed["trials"] == 409 and closed["added_attempts"] == 0
    assert closed["receipts"] == [200, 201]
    (drained,) = (r for r in runs if r["stage"] == "drained")
    assert (
        drained["trial"] == drained["formal"] == "done"
        and drained["slow_requests"] == 2
    )
    stops = [r for r in runs if r["stage"] == "stops"]
    assert [s["direction"] for s in stops] == ["roll", "rollback"]
    for row in stops:
        assert (
            row["actual"].keys() == row["grace_seconds"].keys()
            and not row["unexpected"]
        )
        for name, data in row["actual"].items():
            assert data["stop_ms"] <= row["grace_seconds"][name] * 1000
    (restored,) = (r for r in runs if r["stage"] == "restored")
    assert restored["job_submissions"] == 1 and restored["orphaned"] == 0
    assert (
        restored["original_question"] and restored["reply"] == restored["replay"] == 200
    )
    (terminal,) = (r for r in runs if r["stage"] == "terminal")
    assert (
        terminal["failed"] == 1
        and terminal["active_roots"]
        == terminal["reported_waiting"]
        == terminal["open_questions"]
        == 0
    )
    return {r["args"][0]: r["elapsed_ms"] for r in runs if r["stage"] == "release"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without -O")
    indexes()
    if args.evidence:
        local(args.evidence)

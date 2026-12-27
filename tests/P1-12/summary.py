"""Aggregate complete JSONL runs without combining rounds or environments."""

import json
import sys
from pathlib import Path
from statistics import median


def report(lines):
    rows = [json.loads(line) for line in lines]
    assert rows[-1]["case"] == "PASS" and rows[-1]["shutdown"]
    for row in rows:
        if row["case"] == "G02-audit":
            methods = [r["method"] for r in row["requests"]]
            assert methods.count("POST") == len(row["postings"])
            assert len({r["business_id"] for r in row["postings"]}) == len(
                row["postings"]
            )
            print(
                "external",
                methods.count("POST"),
                methods.count("GET"),
                "duplicates",
                row["repeated"],
            )
        if row["case"] == "comparison":
            print("P1-03 and P1-12", row["save_restore_ms"], "ratios", row["ratios"])
    samples = [r for r in rows if r["case"] == "sample" and r["source"] == "P1-12"]
    if not samples:
        return
    totals = []
    for trial in range(5):
        batch = [r for r in samples if r["trial"] == trial]
        assert [r["step"] for r in batch] == [1, 2, 3, 4]
        totals.append(
            {
                "begin_ms": sum(r["clocks"]["start_ns"] - r["begin_ns"] for r in batch)
                / 1e6,
                "upload_verify_ms": sum(
                    r["clocks"]["commit_ns"] - r["clocks"]["upload_ns"] for r in batch
                )
                / 1e6,
                "commit_ms": sum(
                    r["clocks"]["done_ns"] - r["clocks"]["commit_ns"] for r in batch
                )
                / 1e6,
                "cpu_ms": sum(r["cpu_ns"] for r in batch) / 1e6,
                "uploaded": sum(r["uploaded"] for r in batch),
                "validated": sum(r["validated"] for r in batch),
                "restored": sum(r["restored"] for r in batch),
                "begin_read": sum(req[4] for r in batch for req in r["begin_access"]),
            }
        )
    for field in totals[0]:
        values = [t[field] for t in totals]
        print(field, min(values), median(values), max(values))


if __name__ == "__main__":
    for name in sys.argv[1:]:
        report(Path(name).read_text("utf-8-sig").splitlines())

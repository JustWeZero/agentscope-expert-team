"""Keep timestamps, timings and counts. Drop cookies, bodies, database names and receipts."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
METRICS = {"first_open_ms", "login_ms", "login_response_ms", "reopen_ms"}


def samples(name, file):
    rows = [json.loads(line) for line in file.read_text("utf8").splitlines()]
    assert rows[-1]["case"] == "PASS" and rows[-1]["shutdown"]
    yield {
        "case": "suite",
        "suite": name,
        "utc": rows[0]["utc"],
        "lines": len(rows),
        "file_sha256": sha256(file.read_bytes()).hexdigest(),
        "python": rows[0].get("python"),
        "sources": rows[0].get("sources_lf") or rows[0].get("sha256_lf"),
    }
    for row in rows:
        case = row["case"]
        fields = {"case", "utc"}
        if case == "PASS":
            fields |= {"shutdown"}
        elif name == "P1-07" and case == "browser_sample":
            fields |= METRICS | {"trial"}
        elif name == "P1-07" and case == "browser_summary" and row["metric"] in METRICS:
            fields |= {"metric", "n", "minimum", "median", "maximum"}
        elif (
            name == "P1-08"
            and case in ("http", "summary")
            and row.get("metric") in ("submit", "replay")
        ):
            fields |= {
                "metric",
                "status",
                "server_ms",
                "client_ms",
                "n",
                "server_min_median_max_ms",
                "client_min_median_max_ms",
            }
        elif name == "P1-08" and case == "ledger" and row["key"].startswith("single-"):
            fields |= {"roots", "first_dispatches", "delta"}
        elif case == "comparison":
            yield row
            continue
        elif case == "reconciled":
            fields |= {"counts"}
        elif case in ("cleanup", "control_exit", "pool_cleanup"):
            fields |= {"containers", "volumes", "requests", "child_events"}
        else:
            continue
        yield {k: v for k, v in row.items() if k in fields}


def main():
    parser = argparse.ArgumentParser()
    for flag in ("regression", "sandbox", "bridge", "full"):
        parser.add_argument(flag, type=Path)
    args = parser.parse_args()
    files = {f"P1-{i:02d}": args.regression / f"P1-{i:02d}.jsonl" for i in range(6, 10)}
    files.update(
        {
            "P1-10": args.sandbox / "evidence.jsonl",
            "P1-12 bridge": args.bridge / "evidence.jsonl",
            "P1-12 full": args.full,
        }
    )
    lines = [
        json.dumps(r, ensure_ascii=False)
        for name, file in files.items()
        for r in samples(name, file)
    ]
    (HERE / "regression.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf8", newline="\n"
    )


if __name__ == "__main__":
    main()

"""Keep test outcomes and counters without retaining dialog or credential data."""

import argparse
import json
import re
from collections import Counter
from hashlib import sha256
from pathlib import Path


FIELDS = {
    "browser": ("version", "mode"),
    "cancel": ("ms", "timeline"),
    "continuation": ("first_ms", "second_ms", "recall", "reopened", "mobile", "renamed", "context"),
    "deleted_active": ("observer_cleared",),
    "done": ("index", "level", "elapsed_ms", "input_tokens", "output_tokens"),
    "environment": ("mode", "python", "os", "image"),
    "interaction": ("root", "trial", "ms", "timeline", "refresh", "reopen", "additional_calls"),
    "migrated": ("versions",),
    "other_denied": ("status",),
    "pool_cleanup": ("containers",),
    "reasoning": ("mode", "chars", "separate"),
    "receipt_recovered": ("root", "extra_posts", "submit_status"),
    "reconnect": ("streams", "snapshot_503"),
    "revoked": ("root", "cleared", "previous_cleared"),
    "summary": ("ms_medians", "rounds"),
    "summary_interrupted": ("requests", "automatic_retries"),
    "turn": ("state", "context", "stats", "history"),
    "PASS": (
        "mode", "calls", "cancelled", "deleted", "isolation", "summary_reused", "shutdown",
        "duplicate", "reversed", "gaps", "late", "wrongTaskOrAttempt", "reasoning",
        "aliases", "wire_formats", "secret_boundaries", "duplicate_alias",
    ),
}


def compact(row):
    case = row["case"]
    if case == "audit":
        cols = ("state", "mode", "outcome", "request_id", "input_tokens", "output_tokens",
                "done_events", "checkpoints", "deltas")
        return {
            "root": row["root"],
            "expected": row["expected"],
            "calls": [dict(zip(cols, call[:4] + call[6:], strict=True)) for call in row["rows"]],
        }
    if case == "network":
        counts = Counter((method, status) for method, _, status, _ in row["requests"])
        mutations_and_failures = [
            [method, path, status, rid]
            for method, path, status, rid in row["requests"]
            if (method != "GET" or status >= 400) and re.fullmatch(
                r"api/v1/(?:auth/(?:me|login)|tasks(?:/[0-9]+(?:/cancel)?)?)", path
            )
        ]
        kinds = Counter(kind for _, _, _, kind, _, _ in row["sse"])
        return {
            "http_counts": [[method, status, n] for (method, status), n in sorted(counts.items())],
            "mutations_and_failures": mutations_and_failures,
            "sse_by_kind": dict(kinds),
            "page_error_count": len(row["errors"]),
        }
    if case == "cleanup":
        return {"containers": len(row["containers"].splitlines()), "volumes": len(row["volumes"])}
    if case in FIELDS:
        return {key: row[key] for key in FIELDS[case] if key in row}
    return None


def emit(**row):
    print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha")
    parser.add_argument("dist", type=Path)
    parser.add_argument("logs", type=Path, nargs="+")
    args = parser.parse_args()
    assert re.fullmatch(r"[a-f0-9]{40}", args.sha)
    bundle = {file.relative_to(args.dist).as_posix(): sha256(file.read_bytes()).hexdigest()
              for file in sorted(args.dist.rglob("*")) if file.is_file()}
    assert "index.html" in bundle
    emit(case="source", sha=args.sha, bundle=bundle)
    for path in args.logs:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line == "PASS manual launcher served the bundle and both account roles":
                emit(run=path.stem, case="manual_smoke", bundle=True, anonymous=401, roles=2)
            if not line.startswith("{"):
                continue
            row = json.loads(line)
            fields = compact(row)
            if fields is not None:
                emit(run=path.stem, case=row["case"], utc=row.get("utc"), **fields)


if __name__ == "__main__":
    main()

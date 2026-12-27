"""Filter local test output for sharing. Never copy unfiltered browser or Docker logs."""

import json
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMP = HERE.parents[2] / ".runtime"


def records(name):
    for line in (TEMP / f"p115b-{name}.log").read_text("utf8").splitlines():
        if line.startswith("{"):
            yield json.loads(line)


def save(name, rows):
    content = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in rows
    )
    assert content and all(
        x not in content
        for x in ("http://", "Authorization", "Bearer ", "Users\\", "password")
    )
    (HERE / (name + ".jsonl")).write_text(content, encoding="utf8", newline="\n")


def site(mode):
    rows = list(records(mode + "-final"))
    assert any(r["case"] == "PASS" for r in rows)
    env = rows[0]
    yield {
        **{k: env[k] for k in ("utc", "case", "mode", "python", "os", "image")},
        "source_lf_sha256": sha256(
            json.dumps(env["source_lf"], sort_keys=True).encode()
        ).hexdigest(),
    }
    for row in rows:
        if row["case"] in ("PASS", "execution", "A", "B", "pool_cleanup"):
            yield row


def faults():
    rows = list(records("faults-final"))
    assert any(r["case"] == "PASS" for r in rows)
    for row in rows:
        if "feedbacks" in row or row["case"] in ("browser", "PASS", "pool_cleanup"):
            yield row


def regression():
    for name in (
        "gateway",
        "compat",
        "run",
        "p13fault",
        "driver",
        "browser",
        "turns-final",
        "a-control",
        "a-live",
    ):
        rows = list(records(name))
        assert any(r["case"] == "PASS" for r in rows), name
        for r in rows:
            if r["case"] in (
                "PASS",
                "verified",
                "reconciled",
                "summary_interrupted",
                "vllm",
                "driver_lost",
                "done",
                "receipt_recovered",
                "other_denied",
                "deleted_active",
                "revoked",
                "tools",
                "expired",
                "late_cancel",
                "rollback_after_terminal",
                "wrong_context",
                "missing_store",
                "incomplete",
                "drop",
                "swap",
                "pipe_loss",
                "long_stream",
                "timeout",
            ):
                yield {
                    "suite": name,
                    **{
                        k: v
                        for k, v in r.items()
                        if k
                        in (
                            "case",
                            "utc",
                            "mode",
                            "shutdown",
                            "index",
                            "level",
                            "input_tokens",
                            "output_tokens",
                            "elapsed_ms",
                            "status",
                            "result",
                            "state",
                            "remaining",
                            "next_status",
                            "posts",
                            "completed",
                            "requests",
                            "extra_posts",
                            "automatic_retries",
                            "duplicates",
                            "missing",
                            "total",
                            "followup",
                            "model",
                            "chat_posts",
                            "summary_reused",
                            "observer_cleared",
                        )
                    },
                }
    assert "PASS" in (TEMP / "p115b-bridge.log").read_text("utf8").splitlines()[-1]
    yield {
        "suite": "bridge",
        "case": "PASS",
        "trials": sum(
            line.startswith("bridge ")
            for line in (TEMP / "p115b-bridge.log").read_text("utf8").splitlines()
        ),
    }


if __name__ == "__main__":
    for mode in ("live", "controlled"):
        save(mode, site(mode))
    save("faults", faults())
    for name in ("upgrade", "ledger", "catalog"):
        rows = list(records(name))
        assert rows[-1]["case"] == "PASS"
        save(name, rows)
    for name, log in (("perf-busy", "perf-final"), ("perf", "perf-isolated")):
        rows = list(records(log))
        assert [r["side"] for r in rows if r["case"] == "summary"] == [
            "before",
            "after",
        ]
        save(name, rows)
    save("regression", regression())

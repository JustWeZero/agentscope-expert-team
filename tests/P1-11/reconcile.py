"""Reconcile a captured live run offline. Do not contact a model."""

import json
import sys
from pathlib import Path
from statistics import median


def check(path):
    rows = [
        json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()
    ]
    assert (
        rows[0]["mode"] == "live"
        and rows[-1]["case"] == "PASS"
        and rows[-1]["shutdown"]
    )
    posts = [r for r in rows if r.get("stage") == "post"]
    responses = [r for r in rows if r.get("stage") == "response"]
    ledger = [r for r in rows if r.get("db")]
    assert len(posts) == len(responses) == len(ledger) == 5
    assert (
        len({r["gateway"] for r in posts})
        == len({r["provider"] for r in responses})
        == 5
    )
    assert len({r["db"][3] for r in ledger}) == 5
    for sent, received, sample in zip(posts, responses, ledger, strict=True):
        key, mode, provider, generation, outcome, inputs, outputs, *_ = sample["db"]
        assert mode == "live" and generation and provider and inputs > 0 and outputs > 0
        assert received["status"] == 200 and received["provider"] == provider
        assert sent["gateway"] == received["gateway"] == key
        assert sample["terminal"] and outcome == sample["outcome"] == "completed"
        ns = sample["ns"]
        assert len(ns) >= 3 and ns[0] < sent["ns"] < received["ns"] <= ns[1] < ns[-1]
    rejected = [r for r in rows if r["case"] == "gateway" and not r["db"]]
    assert all(
        not r["terminal"] and r["outcome"] == r["expected"] and r["provider_ms"] == 0
        for r in rejected
    )
    assert {r["outcome"] for r in rejected} == {
        "execution_revoked",
        "model_disabled",
        "configuration_missing",
        "already_registered",
        "binding_revoked",
        "mode_mismatch",
    }
    assert sum(r["outcome"] == "binding_revoked" for r in rejected) == 5
    assert rows[-2]["peer_calls"] == 0
    print(
        json.dumps(
            {
                "requests": len(posts),
                "provider_ids": [r["provider"] for r in responses],
                "tokens": [sum(r["db"][i] for r in ledger) for i in (5, 6)],
                "rejected": len(rejected),
                "after_revocation": 0,
                "medians": {
                    k: median(r[k] for r in ledger)
                    for k in ("total_ms", "first_ms", "provider_ms", "gateway_ms")
                },
            }
        )
    )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("requires assertions")
    check(Path(sys.argv[1]))

"""Reconcile P2-09 late guidance and queued follow-ups by actual root."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P2-09/server")]
from delivery import BASE, compress_with_input, emit, expect, formal_space, late_guide


def verify():
    with formal_space() as (browser, owner, db, gateway, store, server, expert, *_):
        args = browser, owner, db, gateway, store, server, expert
        conversation, instance = late_guide(*args)
        charges = expect(browser.get(f"{BASE}/usage"))
        child, parent = charges["items"]
        assert (
            parent["calls"] == 3
            and parent["continuation"] == 2
            and parent["guide_continuation"] == parent["tool_continuation"] == 1
            and parent["initial"] == 1
        )
        assert child["calls"] == 1 and child["root_id"] != parent["root_id"]
        assert charges["total"]["calls"] == len(server.book) == 4
        compress_with_input(*args, conversation, instance)
        charges = expect(browser.get(f"{BASE}/usage"))
        assert charges == expect(browser.get(f"{BASE}/usage"))
        follow, original, *previous = charges["items"]
        assert previous == [child, parent]
        assert (
            follow["calls"] == 1 and original["calls"] == 3 and original["summary"] == 1
        )
        total = charges["total"]
        assert total["guide_continuation"] == 1 and total["tool_continuation"] == 2
        assert total["unknown"] == total["calls"] == len(server.book) == 8
        assert total["input_tokens"] is total["reported_tokens"] is None
        assert owner.execute(
            "SELECT count(*),count(DISTINCT request_id) FROM model_call"
        ).fetchone() == (8, 8)
        emit(
            "PASS",
            roots=4,
            requests=8,
            unknown=8,
            summary=1,
            tool_continuation=2,
            guide_continuation=1,
            duplicates=0,
        )


if __name__ == "__main__":
    verify()

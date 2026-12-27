"""Reconcile one authorized Qwen run from redacted local evidence, without network access."""

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def read(path):
    return [json.loads(line) for line in path.read_text("utf8").splitlines()]


def main():
    assert __debug__
    chat = read(HERE / "live.jsonl")
    tools = read(HERE / "tools.jsonl")
    api = read(HERE.parent / "live.jsonl")
    web = read(HERE.parents[1] / "P1-14/live.jsonl")
    stats = read(HERE / "onsite.jsonl")
    assert all(s[-1]["case"] == "PASS" for s in (chat, tools, api, web))
    assert [s["stage"] for s in stats] == [
        "before",
        "chat",
        "tools",
        "api",
        "browser",
        "settled",
    ]
    assert len({s["cid"] for s in stats}) == 1
    assert all(s["weights_read_only"] and not s["key_in_logs"] for s in stats)
    for s, n in zip(stats, (0, 2, 3, 4, 6, 6), strict=True):
        assert s["http_status"] == [200] * n
        metrics = s["metrics"]
        assert (
            not metrics["vllm:num_requests_waiting"]
            and not metrics["vllm:num_requests_running"]
        )
        assert metrics["vllm:request_success_total.stop"] == min(n, 5)
    ledger = [x["ledger"][0] for x in chat + tools if "ledger" in x]
    assert len(ledger) == 3
    assert all(
        x["repeat"] == "already_registered" for x in chat + tools if "ledger" in x
    )
    (turn,) = [x for x in api if x["case"] == "ok"]
    assert (
        len(turn["manifest"]) == 1
        and sum(e[1] == "task.done" for e in turn["events"]) == 1
    )
    ledger.extend(r[:7] for r in turn["calls"])
    answer, cancel = [x["rows"][0] for x in web if x["case"] == "audit"]
    assert answer[:3] == ["done", "live", "completed"] and answer[-3:-1] == [1, 1]
    assert cancel[:3] == ["cancelled", "live", "execution_revoked"] and cancel[
        -3:-1
    ] == [0, 0]
    for row in (answer, cancel):
        ledger.append([row[1], *row[3:6], row[2], *row[6:8]])
    assert len(ledger) == 6 and all(
        r[0] == "live" and r[4] == "completed" for r in ledger[:5]
    )
    for col in (1, 2, 3):
        assert all(r[col] for r in ledger) and len({r[col] for r in ledger}) == 6
    for s, n in zip(stats[1:4], (2, 3, 4), strict=True):
        for col, metric in [(5, "prompt"), (6, "generation")]:
            assert (
                sum(r[col] for r in ledger[:n])
                == s["metrics"][f"vllm:{metric}_tokens_total"]
            )
    assert cancel[6:8] == [None, None]
    (net,) = [x for x in web if x["case"] == "network"]
    assert (
        not net["errors"]
        and sum(x[:2] == ["POST", "api/v1/tasks"] for x in net["requests"]) == 2
    )
    assert (
        sum(x[0] == "POST" and x[1].endswith("/cancel") for x in net["requests"]) == 1
    )
    (interaction,) = [x for x in web if x["case"] == "interaction"]
    assert interaction["additional_calls"] == 0
    print(
        json.dumps(
            {
                "post": 6,
                "unique_gateway_ids": 6,
                "unique_provider_ids": 6,
                "unique_generations": 6,
                "completed": 5,
                "cancelled": 1,
                "extra_reopen": 0,
                "web_delta_frames": sum(x[3] == "expert.delta" for x in net["sse"]),
                "cancel_usage": None,
                "provider_abort_metric": stats[-1]["metrics"][
                    "vllm:request_success_total.abort"
                ],
            }
        )
    )


if __name__ == "__main__":
    main()

"""Drive the shipped conversation UI, including refresh and a third turn."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1]), str(HERE.parent / "P1-14")]
import compact
from lab13 import emit
from deploy.dev.model import deepseek_file


def posts():
    # The local launcher keeps the key in a directory named after its container.
    container = (
        os.environ.get("AET_TEST_VLLM_CONTAINER")
        or Path(os.environ["AET_TEST_VLLM_KEY_FILE"]).parent.name
    )
    address = subprocess.check_output(
        ["docker", "port", container, "8000/tcp"], text=True
    ).strip()
    assert address == "127.0.0.1:" + os.environ["AET_TEST_VLLM_PORT"]
    logs = subprocess.check_output(
        ["docker", "logs", container], stderr=subprocess.STDOUT
    )
    return logs.count(b"POST /v1/chat/completions HTTP/")


def reconcile(db, audit, server, follow, last):
    rows = db.execute("""
        SELECT m.task_id,m.request_no,m.step_no,m.purpose,m.request_id::text,
               m.provider_request_id,m.generation_id,m.outcome,m.input_tokens,m.output_tokens,
               c.request_id=m.request_id AS sealed,o.final_request_id IS NOT NULL AS final,
               s.request_id IS NOT NULL AS promoted
        FROM model_call m LEFT JOIN checkpoint c USING(scope_id,task_id,request_id)
        LEFT JOIN expert_output o ON o.final_request_id=m.request_id
        LEFT JOIN context_summary s ON s.request_id=m.request_id ORDER BY m.task_id,m.request_no
    """).fetchall()
    ids = [r[4] for r in rows]
    assert len(set(ids)) == len(rows)
    assert Counter(r[1] for r in audit if r[0] == "post") == Counter(ids)
    assert Counter(
        (r[1], r[3]) for r in audit if r[0] == "response" and r[2] == 200
    ) == Counter((r[4], r[5]) for r in rows)
    assert len({r[5] for r in rows if r[5]}) == len(rows)
    if server:
        assert Counter((r["gateway"], r["provider"]) for r in server.book) == Counter(
            (r[4], r[5]) for r in rows
        )
    completed = [r for r in rows if r[7] == "completed"]
    assert len(completed) == len({r[6] for r in completed if r[6]}) == 4
    assert all(r[10] and r[11] != r[12] for r in completed)
    calls = [r for r in rows if str(r[0]) == follow["task"]["task_id"]]
    assert [(r[3], r[11], r[12]) for r in calls] == [
        ("summary", False, True),
        ("initial", True, False),
    ]
    assert follow["context"]["used"] == sum(calls[-1][8:10])
    assert len({r[2] for r in calls}) == 2
    events = db.execute(
        "SELECT kind,request_id::text FROM event WHERE task_id=%s AND request_id IS NOT NULL ORDER BY event_id",
        (calls[0][0],),
    ).fetchall()
    assert events == [
        ("context.compacting", calls[0][4]),
        ("context.compacted", calls[0][4]),
    ]
    assert sum(sum(r[8:10]) for r in completed) == last["context"]["cumulative"]
    assert last["context"]["partial"] == bool(server)
    for row in rows:
        emit(
            "request",
            task=row[0],
            request_no=row[1],
            step=row[2],
            purpose=row[3],
            gateway=row[4],
            provider=row[5],
            generation=row[6],
            outcome=row[7],
            tokens=row[8:10],
            checkpoint=row[10],
            final=row[11],
            promoted=row[12],
        )
    emit(
        "reconciled",
        posts=len(ids),
        completed=len(completed),
        events=events,
        followup=follow["context"],
        total=last["context"],
        duplicates=0,
        missing=0,
    )


if __name__ == "__main__":
    mode = sys.argv[1]
    vllm = mode == "live" and deepseek_file() is None
    if vllm:
        before = posts()
    compact.run(mode, reconcile=reconcile)
    if vllm:
        delta = posts() - before
        emit("vllm", model="Qwen3.5-9B", chat_posts=delta)
        assert delta == 4
    emit("verified", mode=mode)

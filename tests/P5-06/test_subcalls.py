import asyncio
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "tests/e2e/external"),
    str(ROOT / "tests/P3-04/server"),
]
from mixed import business, members, publish, request, submit, targets, warehouse
from entries import lab
from budget import sandbox_run
from live import publish as native
from cluster import client

from app.checkpoints import Store
from app.models.broker import Broker
from app.models.gateway import Gateway
from app.scheduler import query
from app.waits.resume import scan


def worker():
    data = json.load(sys.stdin)
    with psycopg.connect(data["dsn"], autocommit=True) as db:
        with psycopg.connect(
            data["admin"],
            password=os.environ["POSTGRES_PASSWORD"],
            autocommit=True,
        ) as owner:
            store = Store(client(), os.environ["TEST_P112_BUCKET"])
            ticket = sandbox_run(
                owner,
                db,
                Gateway(Broker("live", [])),
                store,
                data["root"],
                data["outcome"],
            )
    print(json.dumps({"pid": os.getpid(), "lease_epoch": ticket.offer.lease_epoch}))


def run(state, root, outcome):
    env = os.environ.copy()
    if "AET_TEST_RUNNER_IMAGE" not in env:
        image = ROOT / "deploy/runner/offline/runner-amd64.id"
        if not image.is_file():
            pytest.skip("Provision the offline AMD64 Sandbox runner for this integration test.")
        env["AET_TEST_RUNNER_IMAGE"] = image.read_text().strip()
    output = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", __file__],
        input=json.dumps(
            {
                "dsn": state.dsn,
                "admin": state.admin.info.dsn,
                "root": root,
                "outcome": outcome,
            }
        ),
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=150,
    )
    assert output.returncode == 0, output.stderr[-5000:]
    return json.loads(output.stdout.splitlines()[-1])


def model(self):
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    assert self.authorized()
    self.send_response(200)
    if self.path == "/tokenize":
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.send({"count": 512, "max_model_len": 8192}, document=True)
        return
    self.server.book.append(body)
    self.send_header("X-Request-ID", uuid4().hex)
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    receipts = [json.loads(m["content"]) for m in body["messages"] if m["role"] == "tool"]
    generation = "gen_" + uuid4().hex
    if self.server.automatic_finish and not body.get("tools"):
        evidence = json.loads(body["messages"][-1]["content"])
        assert evidence[0]["state"] == "timed_out"
        assert json.loads(evidence[1]["text"])["quantity"] == 13
        self.server.child_results = evidence
        return lab.original_chat(self, generation, "乙仓 13 件，甲仓作业到期。", None, body["stream"])
    if not receipts:
        calls = [("start_job_child", {"arguments": {"quantity": n}}) for n in (7, 13)]
    elif len(receipts) == 2:
        assert all(r["kind"] == "child_handle" and "job_id" not in r for r in receipts)
        if self.server.automatic_finish:
            return lab.original_chat(self, generation, "等待两个仓库的结果。", None, body["stream"])
        calls = [("read_job_child", {"child_id": r["child_id"]}) for r in reversed(receipts)]
    else:
        assert [json.loads(row["text"])["quantity"] for row in receipts[2:]] == [13, 7]
        self.server.child_results = receipts[2:]
        return lab.original_chat(self, generation, "乙仓 13 件，甲仓 7 件。", None, body["stream"])
    items = [
        dict(
            index=i,
            id="inv_" + uuid4().hex,
            type="function",
            function=dict(name=name, arguments=json.dumps(arguments)),
        )
        for i, (name, arguments) in enumerate(calls)
    ]
    for delta, finish in (
        ({"role": "assistant", "content": "", "tool_calls": items}, None),
        ({}, "tool_calls"),
    ):
        self.send(
            dict(
                id=generation,
                model=self.server.model,
                choices=[dict(index=0, delta=delta, finish_reason=finish)],
            )
        )
    self.wfile.write(b"data: [DONE]\n\n")


def complete(state, peer, operation_id):
    peer.complete(operation_id)
    end = monotonic() + 25
    while state.admin.execute(
        "SELECT state FROM external_job WHERE operation_id=%s",
        (operation_id,),
    ).fetchone() != ("succeeded",):
        assert monotonic() < end
        asyncio.run(query.run_once(state.db))
        sleep(0.12)


@pytest.mark.parametrize("automatic_finish", [False, True])
def test_reverse_completion_across_processes(automatic_finish):
    with warehouse("jobs") as peer, members() as state, targets(peer):
        ref = publish(state.user, peer, mode="jobs")
        lab.dual.slot(state.admin)
        _, target = native(
            state,
            kind="native",
            name="隔离子调用",
            job_connection=ref,
            instructions="让两个子调用各提交并读取盘点作业。",
            tools=[
                {"name": key}
                for key in (
                    "start_job",
                    "read_job",
                    "start_job_child",
                    "read_job_child",
                )
            ],
        )
        _, task = submit(state.user, target | {"mode": "mention"}, "核对两个仓库。")
        root = task["root_id"]
        state.model.automatic_finish = automatic_finish
        with patch.object(lab.Handler, "reply", model):
            old = run(state, root, "waiting")
            records = state.admin.execute(
                """SELECT operation_id,job_id,call_path FROM external_job
                   WHERE root_id=%s ORDER BY operation_id""",
                (int(root),),
            ).fetchall()
            assert len(records) == 2
            assert len({row[2] for row in records}) == 2 and all(
                row[2].startswith("child_") for row in records
            )
            assert not state.admin.execute("SELECT 1 FROM active_leases").fetchone()

            complete(state, peer, records[1][0])
            assert scan(state.db) == 0
            assert request(state.user, f"tasks/{root}")["state"] == "waiting"
            if automatic_finish:
                state.admin.execute(
                    "UPDATE external_job SET deadline_at=clock_timestamp()-interval '1 second' WHERE operation_id=%s",
                    (records[0][0],),
                )
                asyncio.run(query.run_once(state.db))
            else:
                complete(state, peer, records[0][0])

            def scan_worker(_):
                with psycopg.connect(state.dsn, autocommit=True) as db:
                    return scan(db)

            with ThreadPoolExecutor(2) as pool:
                assert sorted(pool.map(scan_worker, range(2))) == [0, 1]
            assert scan(state.db) == 0

            new = run(state, root, "done")
            assert old["pid"] != new["pid"] and new["lease_epoch"] == "2"
        final_state = "partial" if automatic_finish else "done"
        assert request(state.user, f"tasks/{root}")["state"] == final_state
        assert state.admin.execute(
            """SELECT count(*) FROM execution_child
               WHERE delivered_step IS NOT NULL AND delivered_wait_version=1""",
        ).fetchone() == ((1 if automatic_finish else 2),)
        assert len([entry for entry in business(peer) if entry["posted"]]) == 2
        assert len([entry for entry in business(peer) if entry["tool"] == "read"]) == (
            1 if automatic_finish else 2
        )
        ordered = records if automatic_finish else reversed(records)
        assert [item["job_id"] for item in state.model.child_results] == [
            str(job_id) for _, job_id, _ in ordered
        ]


if __name__ == "__main__":
    worker()

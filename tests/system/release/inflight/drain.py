"""Prove that a proxy outage does not change acknowledged work."""

import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import httpx
from cluster import (
    BASE,
    PEER,
    SITE,
    compose,
    project,
    record,
    release,
    run,
    sql,
    wait_for,
)
from workload import api, call, command


def callback(seq):
    op, remote, cid, version = sql(
        "SELECT operation_id,remote_id,connection_id,connection_version FROM external_job"
    ).split("|")
    key = json.loads((SITE / "secrets/callbacks").read_text())[cid + ":" + version][
        "secret"
    ]
    stamp = str(int(time.time()))
    data = json.dumps(
        {"operation_id": op, "remote_id": json.loads(remote), "sequence": seq}
    ).encode()
    signed = f"aet-job-callback-v1\n{cid}\n{version}\n{stamp}\n".encode() + data
    headers = {
        "Content-Type": "application/json",
        "X-Job-Timestamp": stamp,
        "X-Job-Signature": hmac.digest(bytes.fromhex(key), signed, "sha256").hex(),
    }
    for _ in range(2):
        response = httpx.post(
            BASE + "api/v1/job-callbacks/" + cid + "/" + version,
            headers=headers,
            content=data,
            trust_env=False,
            timeout=10,
        )
        assert response.status_code == 204, response.status_code
    assert int(sql("SELECT callback_seq FROM external_job")) == seq
    record("callback", seq=seq, original=204, replay=204)


def disconnect(user, root):
    with user.stream("GET", f"tasks/{root}/stream?after=0", timeout=18) as response:
        assert response.status_code == 200
        chunks = response.iter_bytes()
        assert b"connected" in next(chunks)
        start = time.perf_counter()
        compose("restart", "--timeout", "1", "web")
        try:
            for _ in chunks:
                pass
        except (httpx.RemoteProtocolError, httpx.ReadError):
            pass
        elapsed = round((time.perf_counter() - start) * 1000)
    wait_for(lambda: httpx.get(BASE + "healthz", trust_env=False).status_code == 200)
    assert sql("SELECT count(*) FROM active_leases") == "2"
    record("proxy_restart", disconnected=True, elapsed_ms=elapsed, leases_after=2)


def run_drain(user):
    definition = json.loads((SITE / "definitions").read_text())["slow"]
    (PEER / "finish").unlink(missing_ok=True)
    formal = command(user, definition, "slow-formal")
    plan = call(
        user,
        "trials/plan",
        {
            "agent_id": definition["agent_id"],
            "revision": definition["revision"],
            "mode": "live",
            "message": "slow-trial",
        },
        201,
    )
    trial = {"plan_id": plan["plan_id"], "message": "slow-trial"}
    fk, tk = uuid4().hex, uuid4().hex
    original = call(user, "tasks", formal, key=fk)
    accepted = call(user, "trials", trial, 201, key=tk)
    (SITE / "accepted").write_text(
        json.dumps({"original": original, "trial": accepted})
    )
    wait_for(
        lambda: sql("SELECT count(*) FROM model_call WHERE outcome='sending'") == "2"
    )
    assert sql("SELECT count(*) FROM active_leases") == "2"
    queued = call(user, "tasks", formal)
    path = "tasks/" + queued["root_id"]
    cancel = next(
        a for a in call(user, path)["allowed_actions"] if a["command"] == "cancel"
    )
    counts = sql("SELECT count(*) FROM attempt")
    before = json.loads(release("status"))
    assert before["leases"] == 2 and before["queued"] == 1 and before["jobs"] == 1
    with ThreadPoolExecutor(1) as tasks:
        draining = tasks.submit(release, "drain")
        try:
            wait_for(lambda: sql("SELECT accepting FROM deployment_admission") == "f")
            assert call(user, "tasks", formal, key=fk) == original
            assert call(user, "trials", trial, 201, key=tk) == accepted
            for target, body in (("tasks", formal), ("trials", trial)):
                assert (
                    call(user, target, body, 409)["error"]["code"] == "admission_closed"
                )
            assert sql("SELECT count(*) FROM attempt") == counts
            call(user, path + "/cancel", cancel)
            assert call(user, path)["state"] == "cancelled"
            record(
                "closed",
                tasks=409,
                trials=409,
                receipts=[200, 201],
                added_attempts=0,
                cancellation=200,
            )
            callback(1)
            disconnect(user, original["root_id"])
            assert (
                call(user, "trials/" + accepted["id"])["snapshot"]["state"] == "active"
            )
        finally:
            (PEER / "finish").touch()
        draining.result()
    wait_for(
        lambda: call(user, "trials/" + accepted["id"])["snapshot"]["state"] == "done"
    )
    assert call(user, "tasks/" + original["root_id"])["state"] == "done"
    requests = run("docker", "logs", project() + "-provider").splitlines().count("slow")
    assert requests == 2
    record("drained", trial="done", formal="done", slow_requests=requests)
    assert "readyz=503" in release("smoke")


if __name__ == "__main__":
    with closing(api()) as user:
        run_drain(user)

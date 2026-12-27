"""Send through the real API and reconcile the platform terminal with object storage."""

import argparse
from statistics import median
from time import perf_counter, sleep
from uuid import uuid4

import httpx
from lab13 import emit, lab

from app.runner import run_once


def run(mode):
    with (
        lab(mode) as (
            admin,
            db,
            pool,
            gateway,
            store,
            expert,
            server,
            base,
            accounts,
            _services,
        ),
        httpx.Client(
            base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
        ) as api,
    ):
        assert api.post("auth/login", json=accounts["owner"]).status_code == 200
        body = {
            "command": "submit",
            "resource_id": str(expert.resource_id),
            "version": expert.version,
            "message": "只用一句中文说明杭州西湖在哪里。",
        }

        def send():
            t = perf_counter()
            res = api.post("tasks", headers={"Idempotency-Key": uuid4().hex}, json=body)
            emit(
                "submit",
                status=res.status_code,
                request=res.headers.get("x-request-id"),
                ms=(perf_counter() - t) * 1000,
            )
            return res

        assert send().json()["error"]["code"] == "executor_unavailable"
        with pool:
            emit("slot", pid=pool.hello["pid"], holder=pool.holder)
            samples = []

            def turn(case, expected):
                if server:
                    server.scenario = case
                start = perf_counter()
                receipt = send().raise_for_status().json()
                path = "tasks/" + receipt["root_id"]
                until = perf_counter() + 6
                while not (result := run_once(pool, db, gateway, store)):
                    assert perf_counter() < until
                    sleep(0.1)
                elapsed = (perf_counter() - start) * 1000
                snap = api.get(path).raise_for_status().json()
                assert api.get(path).raise_for_status().json() == snap
                task = int(snap["task"]["task_id"])
                calls = admin.execute(
                    "SELECT mode,request_id,provider_request_id,generation_id,outcome,input_tokens,output_tokens,first_ms,provider_ms FROM model_call WHERE task_id=%s",
                    (task,),
                ).fetchall()
                events = admin.execute(
                    "SELECT event_id,kind,lease_epoch,occurred_at FROM event WHERE task_id=%s ORDER BY event_id",
                    (task,),
                ).fetchall()
                cp = admin.execute(
                    "SELECT manifest_key,sha256,bytes FROM checkpoint WHERE task_id=%s",
                    (task,),
                ).fetchall()
                emit(
                    case,
                    result=result,
                    state=snap["state"],
                    answer=snap["answer"],
                    blocked=snap["blocked"],
                    ms=elapsed,
                    events=events,
                    calls=calls,
                    manifest=[(k, h.hex(), size) for k, h, size in cp],
                )
                assert result["outcome"] == expected and len(calls) == int(
                    case != "missing_store"
                )
                assert not snap["progress"] and str(events[-1][0]) == snap["cursor"]
                if expected == "done":
                    assert len(cp) == 1
                    key, digest, size = cp[0]
                    assert store.get(key, digest.hex(), size)
                    state_key, state_hash, state_bytes = admin.execute(
                        """SELECT o.object_key,encode(o.sha256,'hex'),o.bytes FROM object_ref r
                           JOIN stored_object o USING(scope_id,task_id,object_key)
                           WHERE task_id=%s AND logical_name='state'""",
                        (task,),
                    ).fetchone()
                    from app.checkpoints import State

                    verified = State.model_validate_json(
                        store.get(state_key, state_hash, state_bytes)
                    )
                    assert verified.context["request_id"] == str(calls[0][1])
                    emit(
                        "object",
                        task=task,
                        sha256=state_hash,
                        bytes=state_bytes,
                        reply_id=verified.reply_id,
                    )
                    assert (
                        snap["answer"]
                        and snap["state"] == "done"
                        and calls[0][4] == "completed"
                    )
                    assert [x[1] for x in events].count("task.done") == 1
                    assert calls[0][0] == mode
                    samples.append(elapsed)
                else:
                    assert (
                        not cp
                        and not snap["answer"]
                        and snap["blocked"]["code"] == expected
                    )
                assert not admin.execute(
                    "SELECT 1 FROM outbox WHERE task_id=%s AND consumed_at IS NULL",
                    (task,),
                ).fetchone()

            for _ in range(1 if mode == "live" else 5):
                turn("ok", "done")
            if mode == "controlled":
                for case in ("drop", "incomplete", "tools", "swap"):
                    turn(case, "tool_denied" if case == "tools" else "model_incomplete")
                bucket = store.bucket
                store.bucket = "unavailable-" + uuid4().hex
                turn("missing_store", "storage_unavailable")
                store.bucket = bucket
                assert len(server.book) == 9
            emit(
                "summary",
                mode=mode,
                samples=samples,
                median=median(samples),
                peer=len(server.book) if server else None,
            )
    emit("PASS", mode=mode, shutdown=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["deterministic", "controlled", "live"])
    run(parser.parse_args().mode)

"""Removing the runner's DB connection must cause immediate slot retirement."""

from uuid import uuid4

import httpx
from lab13 import emit, lab

from deploy.dev.first_run import background


def check():
    with (
        lab("controlled") as (
            admin,
            db,
            pool,
            gateway,
            store,
            expert,
            server,
            base,
            accounts,
            _,
        ),
        httpx.Client(
            base_url=base, headers={"X-Requested-With": "aet-web"}, trust_env=False
        ) as api,
    ):
        assert api.post("auth/login", json=accounts["owner"]).status_code == 200

        def submit():
            return api.post(
                "tasks",
                headers={"Idempotency-Key": uuid4().hex},
                json={
                    "command": "submit",
                    "message": "故障注入",
                    "resource_id": str(expert.resource_id),
                    "version": expert.version,
                },
            )

        failure = None
        try:
            with background(pool, db, gateway, store) as job:
                db.close()
                assert submit().status_code == 200
                failure = job.exception(timeout=10)
                assert isinstance(
                    failure, RuntimeError
                ) and "idle autocommit connection" in str(failure)
                assert pool.proc.poll() == 0 and not server.book
                assert not admin.execute(
                    "SELECT 1 FROM executor WHERE holder=%s", (pool.holder,)
                ).fetchone()
                response = submit()
                assert (
                    response.status_code == 503
                    and response.json()["error"]["code"] == "executor_unavailable"
                )
                emit(
                    "driver_lost",
                    error=type(failure).__name__,
                    slot_exit=pool.proc.returncode,
                    remaining=0,
                    posts=0,
                    next_status=response.status_code,
                )
        except RuntimeError as exc:
            assert exc is failure
        else:
            raise AssertionError("driver error not reported")
    emit("PASS", shutdown=True)


if __name__ == "__main__":
    check()

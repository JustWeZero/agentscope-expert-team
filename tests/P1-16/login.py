"""Run the same P1-07 login workload on a pre-change or candidate checkout."""

import asyncio
import secrets
import sys
import time
from unittest.mock import patch

from playwright.async_api import async_playwright

from lab import client, environment
from app import identity
from browser import samples


async def run(name, paired=False):
    with (
        environment(name) as (url, db, key, emit),
        client(url) as session,
    ):
        user = ("owner@example.test", "Login7" + secrets.token_hex(10))
        credentials = dict(zip(("email", "password"), user))
        owner = session.post("auth/setup", json=credentials | {"setup_key": key})
        assert owner.status_code == 201 and owner.json()["is_owner"]
        wid = next(w["workspace_id"] for w in owner.json()["workspaces"] if w["kind"] == "personal")
        assert session.post("auth/workspace", json={"workspace_id":wid}).status_code == 200
        assert session.post("auth/logout", json={}).status_code == 204
        derive = identity.derive
        costs = []

        def profile(password, salt):
            before = time.thread_time()
            result = derive(password, salt)
            costs.append(1000 * (time.thread_time() - before))
            return result

        with patch.object(identity, "derive", profile):
            start = time.perf_counter()
            result = session.post("auth/login", json=credentials)
            elapsed = 1000 * (time.perf_counter() - start)
            assert result.status_code == 200 and result.json()["workspace_id"] == wid
            assert len(costs) == 1
            emit("probe", cpu_derive_ms=costs[0], login_ms=elapsed,
                 request_id=result.headers["x-request-id"])
            assert session.post("auth/logout", json={}).status_code == 204

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            def record(case, **fields):
                emit(case, **fields)
                if paired and case in ("workload", "browser_logout"):
                    assert sys.stdin.readline().strip() == "next"

            record("workload", chromium=browser.version, accounts=1, concurrency=1,
                 sessions_before=db.execute("SELECT count(*) FROM login_session").fetchone()[0])
            await samples(browser, url, db, user, record)
            await browser.close()


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1], paired="--paired" in sys.argv[2:]))

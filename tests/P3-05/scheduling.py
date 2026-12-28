"""Time one already admitted direct task on a fresh queue before and after gates."""

import json
import sys
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/P2-06/server"))
from controls import BASE, SCOPE, action, expect, fixture, key, snapshot, submit

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.scheduler import queue


def role(owner, dsn):
    password = uuid4().hex
    owner.execute("CREATE ROLE aet_scheduler")
    owner.execute(
        sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(
            sql.Literal(password)
        )
    )
    for name in ("scheduler", "checkpoint", "model", "runner"):
        owner.execute((ROOT / f"db/{name}_grants.sql").read_text(encoding="utf8"))
    return make_conninfo(dsn, user="aet_runner", password=password)


def dispatch(db, holder):
    offer = queue.scan(db, holder)
    assert offer
    ticket = queue.claim(db, holder, offer, timedelta(seconds=120))
    assert ticket and queue.apply(db, holder, ticket, "start")
    return ticket


def main():
    with (
        fixture() as (dsn, owner, user, _),
        psycopg.connect(role(owner, dsn), autocommit=True) as db,
    ):
        holder = owner.execute("SELECT holder FROM executor").fetchone()[0]
        route = Connection(SCOPE, uuid4(), "fixture", "loopback", "deterministic")
        expert = publish(
            owner,
            SCOPE,
            Broker("deterministic", [(route, None)]),
            route,
            context_limit=8192,
        )
        times = []
        eligible = []
        for _ in range(5):
            root = expect(submit(user, expert))["root_id"]
            start = perf_counter()
            claimed = dispatch(db, holder)
            times.append(round(1000 * (perf_counter() - start), 3))
            assert claimed.offer.message.root_id == root
            elapsed = owner.execute(
                "SELECT extract(epoch FROM claimed_at-eligible_at)*1000 FROM scheduler_dispatch_timing WHERE task_id=%s",
                (int(claimed.offer.message.task_id),),
            ).fetchone()[0]
            eligible.append(round(float(elapsed), 3))
            expect(
                user.post(
                    f"{BASE}/tasks/{root}/cancel",
                    json=action(snapshot(user, root), "cancel"),
                    headers=key(),
                )
            )
        migration = owner.execute(
            "SELECT max(version) FROM schema_migrations"
        ).fetchone()[0]
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "migration": migration,
                    "scan_claim_start_ms": times,
                    "median_ms": median(times),
                    "eligible_to_claim_ms": eligible,
                    "eligible_median_ms": median(eligible),
                }
            )
        )


if __name__ == "__main__":
    main()

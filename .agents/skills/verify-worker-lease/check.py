"""Bounded exhaustive check of the actual worker lease predicate."""
import os
import sys
from itertools import product
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from server.m1 import runs  # noqa: E402


def test_dsn():
    if os.getenv("M1_TEST_DSN"):
        return os.environ["M1_TEST_DSN"]
    for directory in (ROOT / ".data/m2", ROOT / ".data"):
        path = directory / "m1-test.dsn"
        if path.is_file() and (directory / "m1pg/postmaster.pid").is_file():
            return path.read_text().strip()
    raise SystemExit("Set M1_TEST_DSN to a disposable PostgreSQL test database.")


def check(db):
    db.execute("SET LOCAL search_path = pg_temp, pg_catalog")
    db.execute("""
        CREATE TEMP TABLE m1_runs AS SELECT 'alpha' tenant, 'r1' run_id,
            'alice' subject, 'mock' mode, 'RUNNING' status;
        CREATE TEMP TABLE m1_nodes AS SELECT 'alpha' tenant, 'r1' run_id,
            'checker' role, 2 epoch, 1 spec_version, 'LEASED' state;
        CREATE TEMP TABLE m1_attempts AS SELECT 'alpha' tenant, 'r1' run_id,
            'checker' role, 2 epoch, 1 spec_version, 'a2' attempt_id, 'w2' worker,
            NULL::text snapshot_digest, NULL::timestamptz heartbeat_at,
            NULL::timestamptz finished_at, now() lease_until
    """)
    current = dict(tenant="alpha", run_id="r1", subject="alice", mode="mock",
                   role="checker", epoch=2, spec_version=1, attempt_id="a2",
                   worker="w2", snapshot={"version": 2})
    other = dict(tenant="beta", run_id="r2", subject="bob", mode="real",
                 role="leader", epoch=1, spec_version=2, attempt_id="a1",
                 worker="w1", snapshot={"version": 1})
    db.execute("UPDATE m1_attempts SET snapshot_digest=%s",
               (runs.core.digest(runs.dump(current["snapshot"])),))
    count = accepted = 0
    for status, state, finished, expired in product(
        ("RUNNING", "CANCELLED"), ("LEASED", "READY"), (False, True), (False, True)
    ):
        db.execute("UPDATE m1_runs SET status=%s", (status,))
        db.execute("UPDATE m1_nodes SET state=%s", (state,))
        db.execute("""UPDATE m1_attempts SET finished_at=CASE WHEN %s THEN now() END,
                      lease_until=now() + %s * interval '1 day'""", (finished, -1 if expired else 1))
        for bits in product((False, True), repeat=len(current)):
            changed = [key for key, bit in zip(current, bits, strict=True) if bit]
            job = current | {key: other[key] for key in changed}
            expected = (status == "RUNNING" and state == "LEASED"
                        and not finished and not expired and not changed)
            actual = runs.valid(db, job)
            if actual != expected:
                raise SystemExit(f"FAIL {status=} {state=} {finished=} {expired=} "
                                 f"{changed=} {expected=} {actual=}")
            count += 1
            accepted += actual
    print(f"PASS {count} cases, {accepted} accepted, {count - accepted} rejected")


if __name__ == "__main__":
    from unittest.mock import patch

    with psycopg.connect(test_dsn(), row_factory=dict_row) as conn:
        with conn.transaction(force_rollback=True), patch.object(runs, "_runnable", return_value=True):
            check(conn)

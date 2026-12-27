"""Compare logical rows visited for exactly one scoped receipt, on identical data."""

from hashlib import sha256
from statistics import median

import psycopg
from cases import A, create_root, one, seed
from psycopg.conninfo import make_conninfo

from app.storage import scoped
from app.storage.migrate import migrate

LOOKUP = """SELECT receipt_id, root_id FROM receipt
    WHERE scope_id=%s AND command='submit' AND key_hash=%s"""
ARGS = (1, sha256(b"1250").digest())


def profile(db, emit):
    samples = {"default": [], "sequential_control": []}
    db.execute("SET ROLE member_test")
    for i in range(5):
        for mode in list(samples) if i % 2 == 0 else reversed(samples):
            with scoped(db, A):
                if mode == "sequential_control":
                    db.execute(
                        "SET LOCAL enable_indexscan=off; SET LOCAL enable_bitmapscan=off"
                    )
                result = db.execute(LOOKUP, ARGS).fetchall()
                assert len(result) == 1 and result[0][1] == 1
                plan = one(
                    db, "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + LOOKUP, *ARGS
                )[0]
                scan = plan["Plan"]
                assert scan["Relation Name"] == "receipt"
                assert scan["Actual Rows"] == 1 and scan["Actual Loops"] == 1
                rows = (
                    scan["Actual Rows"]
                    + scan.get("Rows Removed by Filter", 0)
                    + scan.get("Rows Removed by Index Recheck", 0)
                )
                if mode == "default":
                    assert scan.get("Index Name") == "receipt_pkey" and rows == 1
                else:
                    assert scan["Node Type"] == "Seq Scan" and rows == 10000
                samples[mode].append(plan["Execution Time"])
                emit(
                    "receipt_explain",
                    run=i + 1,
                    mode=mode,
                    query=LOOKUP,
                    args=[1, ARGS[1].hex()],
                    result=result,
                    receipt_rows_visited=rows,
                    plan=plan,
                )
    db.execute("RESET ROLE")
    for mode, times in samples.items():
        emit(
            "lookup_timing",
            mode=mode,
            samples_ms=times,
            median_ms=median(times),
            min_ms=min(times),
            max_ms=max(times),
        )


def verify(control, dsn, emit):
    control.execute("CREATE DATABASE p106_plans TEMPLATE template0")
    with psycopg.connect(
        make_conninfo(dsn, dbname="p106_plans"), autocommit=True
    ) as db:
        migrate(db)
        seed(db)
        with db.transaction():
            for scope in range(1, 5):
                _, root = create_root(db, scope)
                db.execute(
                    """INSERT INTO receipt(scope_id,command,key_hash,input_hash,root_id)
                    SELECT %s,'submit',sha256(i::text::bytea),sha256('input'),%s
                    FROM generate_series(1,2500) i""",
                    (scope, root),
                )
        db.execute("ANALYZE receipt")
        before = db.execute(
            "SELECT scope_id,count(*) FROM receipt GROUP BY 1 ORDER BY 1"
        ).fetchall()
        assert before == [(i, 2500) for i in range(1, 5)]
        assert migrate(db) == []
        after = db.execute(
            "SELECT scope_id,count(*) FROM receipt GROUP BY 1 ORDER BY 1"
        ).fetchall()
        assert after == before
        emit("populated_rerun", before=before, after=after, additional_rows=0)
        profile(db, emit)

import hashlib
import os
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.storage.migrate import MigrationError, migrate

ROOT = Path(__file__).resolve().parents[2]
COMMAND = [sys.executable, "-m", "app.storage.migrate"]


def tables(conn):
    return [
        name
        for (name,) in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1"
        )
    ]


def history(conn):
    return conn.execute("""
        SELECT version, filename, sha256, applied_at::text
        FROM public.schema_migrations ORDER BY version
    """).fetchall()


def empty_counts(conn):
    counts = {}
    for name in tables(conn):
        if name != "schema_migrations":
            query = sql.SQL("SELECT count(*) FROM {}").format(
                sql.Identifier("public", name)
            )
            counts[name] = conn.execute(query).fetchone()[0]
    assert "task" in counts and not any(counts.values()), counts
    return counts


def wait_blocked(control, waiter, blocker):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if control.execute(
            "SELECT %s = ANY(pg_blocking_pids(%s))", (blocker, waiter)
        ).fetchone()[0]:
            return
        time.sleep(0.01)
    raise AssertionError(f"Backend {waiter} did not block behind {blocker}")


def interrupt_and_recover(control, dsn, files, emit):
    control.execute("""
        CREATE FUNCTION public.pause_after_task() RETURNS event_trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF to_regclass('public.task') IS NOT NULL THEN
                PERFORM pg_advisory_xact_lock(106);
            END IF;
        END $$;
        CREATE EVENT TRIGGER pause_task ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
            EXECUTE FUNCTION public.pause_after_task()
    """)
    try:
        with (
            psycopg.connect(dsn, autocommit=True) as victim,
            psycopg.connect(dsn, autocommit=True) as first,
            psycopg.connect(dsn, autocommit=True) as second,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            pid = victim.info.backend_pid
            with control.transaction():
                control.execute("SELECT pg_advisory_xact_lock(106)")
                interrupted = pool.submit(migrate, victim)
                wait_blocked(control, pid, control.info.backend_pid)
                killed = control.execute(
                    "SELECT pg_terminate_backend(%s, 5000)", (pid,)
                ).fetchone()[0]
                assert killed
                try:
                    interrupted.result(timeout=5)
                except psycopg.OperationalError as exc:
                    failure = type(exc).__name__
                else:
                    raise AssertionError("Interrupted migration reported success")
                remaining = tables(control)
                assert remaining == [], remaining
                emit(
                    "migration_interrupted",
                    after="CREATE TABLE public.task",
                    pid=pid,
                    terminated=killed,
                    error=failure,
                    public_tables=remaining,
                )

                retry = pool.submit(migrate, first)
                wait_blocked(control, first.info.backend_pid, control.info.backend_pid)
                rival = pool.submit(migrate, second)
                wait_blocked(control, second.info.backend_pid, first.info.backend_pid)
            applied = [retry.result(timeout=10), rival.result(timeout=10)]
            assert applied == [files, []], applied
    finally:
        control.execute(
            "DROP EVENT TRIGGER pause_task; DROP FUNCTION public.pause_after_task()"
        )
    emit(
        "migration_recovered",
        concurrent_applied=applied,
        history=history(control),
        business_rows=empty_counts(control),
    )


def check_drift(conn, emit):
    original = history(conn)
    conn.execute(
        "UPDATE public.schema_migrations SET sha256 = repeat('0', 64) WHERE version = 1"
    )
    changed = history(conn)
    try:
        migrate(conn)
    except MigrationError as exc:
        assert history(conn) == changed != original
        emit("migration_drift", version=1, rejected=str(exc), history_after=changed)
    else:
        raise AssertionError("Modified migration history was accepted")
    conn.execute(
        "UPDATE public.schema_migrations SET sha256 = %s WHERE version = 1",
        (original[0][2],),
    )
    assert history(conn) == original


def command(dsn):
    return subprocess.run(
        COMMAND,
        cwd=ROOT,
        env={**os.environ, "DATABASE_URL": dsn},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def check_config(dsn, emit):
    password = conninfo_to_dict(dsn)["password"]
    for case, invalid in (
        ("missing_database", make_conninfo(dsn, dbname="")),
        ("authentication_failed", make_conninfo(dsn, password=password + "x")),
    ):
        result = command(invalid)
        assert (
            result.returncode == 1
            and result.stderr
            and "Traceback" not in result.stderr
        )
        assert password not in result.stdout + result.stderr
        emit(
            "migration_config",
            fault=case,
            exit_code=result.returncode,
            error=result.stderr.strip(),
        )


def benchmark(control, dsn, emit):
    samples = {"empty": [], "rerun": []}
    expected = [row[:3] for row in history(control)]
    expected_rows = empty_counts(control)
    for i in range(1, 6):
        name = f"p106_timing_{i}"
        control.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(name)
            )
        )
        target = make_conninfo(dsn, dbname=name)
        with psycopg.connect(target, autocommit=True) as conn:
            assert tables(conn) == []
            previous = []
            for phase, timings in samples.items():
                start = time.perf_counter_ns()
                result = command(target)
                elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000
                assert result.returncode == 0, result.stderr
                rows = empty_counts(conn)
                current = history(conn)
                assert (
                    rows == expected_rows and [row[:3] for row in current] == expected
                )
                assert not previous or current == previous
                previous = current
                timings.append(elapsed_ms)
                emit(
                    "migration_command",
                    run=i,
                    phase=phase,
                    ms=elapsed_ms,
                    exit_code=result.returncode,
                    output=result.stdout.strip(),
                    history=current,
                    business_rows=rows,
                )
    for phase, timings in samples.items():
        emit(
            "migration_timing",
            phase=phase,
            command="python -m app.storage.migrate",
            samples_ms=timings,
            median_ms=statistics.median(timings),
            min_ms=min(timings),
            max_ms=max(timings),
            baseline="无基线",
        )


def verify(dsn, emit):
    paths = sorted((ROOT / "db" / "migrations").glob("*.sql"))
    files = [path.name for path in paths]
    check_config(dsn, emit)
    with psycopg.connect(dsn, autocommit=True) as control:
        assert tables(control) == []
        interrupt_and_recover(control, dsn, files, emit)
        assert [row[:3] for row in history(control)] == [
            (
                i,
                path.name,
                hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest(),
            )
            for i, path in enumerate(paths, 1)
        ]
        check_drift(control, emit)
        benchmark(control, dsn, emit)

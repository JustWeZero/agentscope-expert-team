"""Run from the repository root with Python 3.12 and the locked psycopg binary."""

import hashlib
import json
import platform
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg
from psycopg.conninfo import make_conninfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

import cases
import cluster
import migrations
import plans
from app.storage import migrate


def sources():
    paths = [
        *HERE.glob("*.py"),
        ROOT / "tests/migration_checks.py",
        *(ROOT / "app/storage").glob("*.py"),
        *(ROOT / "db/migrations").glob("*.sql"),
    ]
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(
            p.read_text(encoding="utf-8").encode()
        ).hexdigest()
        for p in sorted(paths)
    }


def verify_initial_catalog(control, dsn, emit):
    control.execute("CREATE DATABASE p106_initial TEMPLATE template0")
    target = make_conninfo(dsn, dbname="p106_initial")
    name = "0001_initial.sql"
    with (
        TemporaryDirectory() as temp,
        psycopg.connect(target, autocommit=True) as db,
    ):
        initial = Path(temp)
        (initial / name).write_bytes((migrate.MIGRATIONS / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", initial):
            assert migrate.migrate(db) == [name]
        cases.catalog(db, emit)


def main():
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    args = sys.argv[1:]
    if args not in ([], ["--migrations"]):
        raise SystemExit("Usage: python tests/P1-06/run.py [--migrations]")
    migration_only = bool(args)
    output = HERE / ".runtime" / ("migration-replay.jsonl" if migration_only else "replay.jsonl")
    output.parent.mkdir(exist_ok=True)
    with output.open("w", encoding="utf-8", newline="\n") as log:

        def emit(case, **fields):
            row = dict(case=case, utc=datetime.now(UTC), **fields)
            print(
                json.dumps(row, default=str, ensure_ascii=False), file=log, flush=True
            )
            print(case, fields if case.endswith("timing") else "", flush=True)

        files = sources()
        with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
            emit(
                "environment",
                host=platform.platform(),
                python=platform.python_version(),
                psycopg=psycopg.__version__,
                postgres=cluster.PG,
                db=db.execute("""
                 SELECT version(), current_setting('transaction_isolation'),
                        current_setting('fsync'),current_setting('synchronous_commit')""").fetchone(),
                head=subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                sources_lf=files,
                command=" ".join(["python", "tests/P1-06/run.py", *args]),
                external_business_requests=0,
            )
            migrations.verify(dsn, emit)
            if not migration_only:
                verify_initial_catalog(db, dsn, emit)
                cases.verify(db, dsn, emit, current=True)
                plans.verify(db, dsn, emit)
        assert files == sources()
        emit("PASS", shutdown=True)


if __name__ == "__main__":
    main()

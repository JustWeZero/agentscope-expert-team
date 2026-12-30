"""Alternate CLI history checks on two databases cloned at schema 0089."""

import io
import json
import os
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import psycopg
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[2]
LAB = runpy.run_path(str(ROOT / "tests/P1-12/lab.py"))


def main():
    archive = subprocess.check_output(
        ["git", "archive", "da361aa", "app/storage", "db/migrations"], cwd=ROOT
    )
    with TemporaryDirectory() as tmp, LAB["cluster"](storage=False), LAB["db"]() as db:
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(tmp, filter="data")

        def check(version, install=False):
            conn = make_conninfo(
                host="127.0.0.1",
                port=os.environ["TEST_PG"],
                user="postgres",
                password=os.environ["POSTGRES_PASSWORD"],
                dbname=f"sample{version}",
            )
            start = perf_counter()
            result = subprocess.check_output(
                [sys.executable, "-B", "-m", "app.storage.migrate"],
                env=os.environ | {"DATABASE_URL": conn},
                text=True,
                cwd=tmp if version == 89 else ROOT,
            )
            elapsed = round(1000 * (perf_counter() - start), 2)
            assert ("Applied " if install else "Database is up to date.") in result
            with psycopg.connect(conn) as sample:
                assert sample.execute(
                    "SELECT max(version) FROM schema_migrations"
                ).fetchone() == (version,)
            return elapsed

        db.execute("CREATE DATABASE sample89")
        check(89, True)
        db.execute("CREATE DATABASE sample91 TEMPLATE sample89")
        check(91, True)
        samples = {89: [], 91: []}
        for _ in range(7):
            for version, times in samples.items():
                times.append(check(version))
        print(
            json.dumps(
                {
                    "elapsed_ms": samples,
                    "median_ms": {k: median(v) for k, v in samples.items()},
                }
            )
        )


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions required")
    main()

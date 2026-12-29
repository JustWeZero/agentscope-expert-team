"""Run the installed CLI against a disposable, loopback-only database."""

import json
import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter

from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[2]


def command(*args, expect=0, module="ops.migrations", cwd=ROOT):
    conn = make_conninfo(
        host="127.0.0.1",
        port=os.environ["TEST_PG"],
        dbname="postgres",
        user="postgres",
        password=os.environ["POSTGRES_PASSWORD"],
    )
    start = perf_counter()
    proc = subprocess.run(
        [sys.executable, "-B", "-m", module, *map(str, args)],
        cwd=cwd,
        check=False,
        env=os.environ | {"DATABASE_URL": conn},
        capture_output=True,
        encoding="utf8",
    )
    milliseconds = round(1000 * (perf_counter() - start), 2)
    assert proc.returncode == expect, (args, proc.stdout, proc.stderr)
    if module == "app.storage.migrate":
        return milliseconds, proc.stdout.strip()
    return milliseconds, [json.loads(line) for line in proc.stdout.splitlines()]

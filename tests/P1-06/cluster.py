import os
import secrets
import subprocess
import time
from contextlib import contextmanager

import psycopg

PG = "postgres@sha256:d8b7ec839863b06e7767043b78fe457abac4a467d515669f33db72fa6a232f0d"


@contextmanager
def cluster():
    password = secrets.token_hex(24)
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "-p",
            "127.0.0.1::5432",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_DB=p106",
            PG,
        ],
        env={**os.environ, "POSTGRES_PASSWORD": password},
        text=True,
    ).strip()
    try:
        address = subprocess.check_output(
            ["docker", "port", cid, "5432/tcp"], text=True
        ).strip()
        dsn = (
            f"postgresql://postgres:{password}@{address}/p106"
            "?hostaddr=127.0.0.1&connect_timeout=2"
        )
        deadline = time.monotonic() + 30
        while True:
            try:
                psycopg.connect(dsn).close()
                break
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        yield dsn
    finally:
        subprocess.run(
            ["docker", "rm", "-fv", cid], check=True, stdout=subprocess.DEVNULL
        )

import os
import secrets
import subprocess
import time
from contextlib import contextmanager

import boto3
import psycopg
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

PG = "postgres@sha256:d8b7ec839863b06e7767043b78fe457abac4a467d515669f33db72fa6a232f0d"
FS = "rustfs/rustfs@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
BUCKET = "p103"
env = os.environ


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def db():
    return psycopg.connect(
        host="127.0.0.1",
        port=env["TEST_PG"],
        user="postgres",
        password=env["POSTGRES_PASSWORD"],
        dbname="postgres",
        autocommit=True,
    )


def client():
    return boto3.client(
        "s3",
        endpoint_url=env["TEST_URL"],
        region_name="us-east-1",
        aws_access_key_id=env["RUSTFS_ACCESS_KEY"],
        aws_secret_access_key=env["RUSTFS_SECRET_KEY"],
        config=Config(
            proxies={},
            retries={"max_attempts": 0},
            read_timeout=4,
            connect_timeout=2,
            s3={"addressing_style": "path"},
        ),
    )


def ready(probe):
    for _ in range(80):
        try:
            return probe()
        except (BotoCoreError, ClientError, psycopg.OperationalError):
            time.sleep(0.25)
    return probe()


@contextmanager
def cluster():
    ids = []

    def start(image, port, *names):
        options = []
        for name in names:
            env[name] = secrets.token_hex(16)
            options.extend(["-e", name])
        cid = docker("run", "-d", "-p", f"127.0.0.1::{port}", *options, image)
        ids.append(cid)
        return docker("port", cid, str(port)).split(":")[-1]

    try:
        env["TEST_PG"] = start(PG, 5432, "POSTGRES_PASSWORD")
        env["TEST_URL"] = "http://127.0.0.1:" + start(
            FS, 9000, "RUSTFS_ACCESS_KEY", "RUSTFS_SECRET_KEY"
        )
        ready(db).close()
        s = client()
        ready(s.list_buckets)
        s.create_bucket(Bucket=BUCKET)
        yield ids[-1]
    finally:
        if ids:
            docker("rm", "-fv", *ids)

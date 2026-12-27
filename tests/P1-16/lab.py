"""Disposable PostgreSQL, production ASGI app and request log for X01."""

import hashlib
import json
import os
import platform
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.responses import FileResponse

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / ".runtime"
sys.path[:0] = [str(ROOT), str(HERE.parent / "P1-07"), str(HERE.parent / "P1-06")]

import cluster
import run as setup_lab
from app.storage import migrate


def client(url):
    return httpx.Client(
        base_url=url + "/api/v1/",
        headers={"X-Requested-With": "aet-web"},
        trust_env=False,
        timeout=15,
    )


def role(db, dsn, name, grants):
    password = secrets.token_urlsafe(32)
    db.execute(
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(name), sql.Literal(password)
        )
    )
    db.execute((ROOT / "db" / grants).read_text(encoding="utf8"))
    return make_conninfo(dsn, user=name, password=password)


def sources():
    files = [
        *ROOT.glob("app/identity/**/*.py"),
        *ROOT.glob("app/api/**/*.py"),
        *ROOT.glob("db/**/*.sql"),
        *ROOT.glob("web/src/**/*"),
        *HERE.glob("*.py"),
        HERE / "spaces.html",
        Path(cluster.__file__),
        HERE.parent / "P1-07" / "browser.py",
        Path(setup_lab.__file__),
        ROOT / "uv.lock",
        ROOT / "web/package-lock.json",
    ]
    hashes = {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(
            p.read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest()
        for p in sorted(files) if p.is_file()
    }
    for path in sorted(setup_lab.DIST.rglob("*")):
        if path.is_file():
            name = path.relative_to(setup_lab.DIST).as_posix()
            hashes[f"web/dist/{name}"] = hashlib.sha256(
                path.read_bytes().replace(b"\r\n", b"\n")
            ).hexdigest()
    return hashes


@contextmanager
def environment(name, *, workspace_review=False):
    assert __debug__ and (setup_lab.DIST / "index.html").is_file()
    OUT.mkdir(exist_ok=True)
    with (OUT / f"{name}.jsonl").open("x", encoding="utf8", newline="\n") as log:
        def emit(case, **fields):
            row = dict(utc=datetime.now(UTC).isoformat(), case=case, **fields)
            print(json.dumps(row, ensure_ascii=False, default=str), file=log, flush=True)
            if case != "http":
                print(case, fields if case.endswith("summary") else "", flush=True)

        async def timed(scope, receive, send):
            if workspace_review and scope["type"] == "http" and scope["path"] == "/spaces.html" and scope["method"] == "GET":
                page = FileResponse(HERE / "spaces.html", headers={"Cache-Control": "no-store"})
                return await page(scope, receive, send)
            if scope["type"] != "http" or not scope["path"].startswith("/api/"):
                return await app(scope, receive, send)
            started = time.perf_counter()
            status = None
            async def trace(message):
                nonlocal status
                if message["type"] == "http.response.start":
                    status = message["status"]
                await send(message)
                if message["type"] == "http.response.body" and not message.get("more_body"):
                    emit(
                        "http", path=scope["path"], method=scope["method"], status=status,
                        request_id=scope["state"]["request_id"],
                        ms=(time.perf_counter() - started) * 1000,
                    )
            await app(scope, receive, trace)

        app = setup_lab.app
        key = secrets.token_urlsafe(32)
        try:
            with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
                applied = migrate.migrate(db)
                assert migrate.migrate(db) == []
                emit(
                    "environment", host=platform.platform(), python=platform.python_version(),
                    cores=os.cpu_count(), postgres=cluster.PG, psycopg=psycopg.__version__,
                    settings=db.execute("""SELECT version(), current_setting('transaction_isolation'),
                         current_setting('fsync'),current_setting('synchronous_commit')""").fetchone(),
                    head=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                    applied=applied, sources_lf=sources(),
                )
                auth = role(db, dsn, "aet_identity", "identity_grants.sql")
                tasks = role(db, dsn, "aet_tasks", "task_grants.sql")
                with (
                    patch.dict(os.environ, TASK_DATABASE_URL=tasks),
                    patch.object(setup_lab, "app", timed),
                    setup_lab.server(auth, key) as url,
                ):
                    yield url, db, key, emit
        except BaseException as exc:
            emit("failure", kind=type(exc).__name__)
            raise
        emit("PASS", shutdown=True)

"""Fresh database, object service, private scheduler, Web API and isolated agent slot."""

import json
import os
import platform
import runpy
import secrets
import sys
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
storage = runpy.run_path(str(HERE.parent / "P1-12/lab.py"))
sys.path[:0] = [str(HERE.parent / "P1-10"), str(HERE / "compat")]
import lab_env
from peer import peer

from app.catalog.presets import publish
from app.checkpoints import Store
from app.models.broker import ENDPOINT, Broker, Connection
from app.models.gateway import Gateway
from app.runner.pool import Pool
from app.storage import Scope, migrate


def emit(case, **data):
    print(
        json.dumps(
            dict(utc=datetime.now(UTC).isoformat(), case=case, **data), default=str
        ),
        flush=True,
    )


def connect_model(scope, mode, server=None, stream=True, *, deepseek_key_file=None):
    if deepseek_key_file is not None:
        if mode != "live":
            raise ValueError("DeepSeek requires an explicit live run")
        key = SecretStr(Path(deepseek_key_file).read_text("utf-8-sig").strip())
        route = Connection(
            scope,
            uuid4(),
            "deepseek",
            "deepseek-flash",
            mode,
            ENDPOINT,
            uuid4(),
            stream,
            stream,
        )
        return Broker(mode, [(route, key)]), route
    if mode == "deterministic":
        route = Connection(scope, uuid4(), "fixture", "fixed", "deterministic")
        return Broker(mode, [(route, None)]), route
    if mode == "live":
        port = int(os.environ["AET_TEST_VLLM_PORT"])
        key = SecretStr(
            Path(os.environ["AET_TEST_VLLM_KEY_FILE"]).read_text("ascii").strip()
        )
        route = Connection(
            scope,
            uuid4(),
            "local-vllm",
            "Qwen3.5-9B",
            mode,
            f"http://127.0.0.1:{port}/v1/chat/completions",
            uuid4(),
            stream,
            stream,
        )
        return Broker(mode, [(route, key)], local_vllm_port=port), route
    assert mode == "controlled"
    route = Connection(
        scope,
        uuid4(),
        "controlled",
        server.model,
        mode,
        server.base + "/v1/chat/completions",
        uuid4(),
        stream,
        stream,
    )
    return Broker(mode, [(route, SecretStr(server.secret))]), route


@contextmanager
def lab(
    mode,
    *,
    lease=30,
    owner_password=None,
    tools=(),
    deepseek_key_file=None,
    member_copy=False,
):
    assert __debug__
    image = (ROOT / "deploy/runner/offline/runner-amd64.id").read_text().strip()
    lab_env.OUT = HERE / ".runtime" / lab_env.POOL
    lab_env.lab.OUT = lab_env.OUT
    lab_env.emit = emit
    lab_env.OUT.mkdir(parents=True)
    files = [
        p
        for d in (
            "app",
            "contracts",
            "deploy/runner",
            "deploy/dev",
            "db",
            "web/src",
            "tests/P1-13",
            "tests/P1-14",
        )
        for p in (ROOT / d).rglob("*")
        if p.suffix in (".py", ".sql", ".vue", ".js", ".css")
        and "offline" not in p.parts
        and ".runtime" not in p.parts
    ]
    emit(
        "environment",
        mode=mode,
        python=platform.python_version(),
        os=platform.platform(),
        pool=lab_env.POOL,
        image=image,
        source_lf={
            p.relative_to(ROOT).as_posix(): sha256(
                p.read_text("utf8").encode()
            ).hexdigest()
            for p in files
        },
    )
    try:
        with (
            storage["cluster"]() as services,
            storage["db"]() as admin,
            peer() if mode == "controlled" else nullcontext() as server,
        ):
            applied = migrate.migrate(admin)
            assert applied == [
                "0001_initial.sql",
                "0002_identity.sql",
                "0003_revision_message.sql",
                "0004_dispatch.sql",
                "0005_sandbox.sql",
                "0006_checkpoints.sql",
                "0007_models.sql",
                "0008_expert.sql",
                "0009_turns.sql",
                "0010_conversations.sql",
                "0011_context.sql",
                "0012_reasoning.sql",
                "0013_requests.sql",
                "0014_tools.sql",
                "0015_tool_display.sql",
                "0016_registration.sql",
                "0017_recovery.sql",
                "0018_activity.sql",
                "0019_public_signup.sql",
            ] and not migrate.migrate(admin)
            emit("migrated", versions=applied)
            f = lab_env.live.fixture
            accounts = f.seed(admin, emit, owner_password=owner_password)
            dsn = make_conninfo(
                host="127.0.0.1",
                port=os.environ["TEST_PG"],
                dbname="postgres",
                user="postgres",
                password=os.environ["POSTGRES_PASSWORD"],
            )
            auth = f.role(admin, dsn, "aet_identity", "identity_grants.sql", emit)
            tasks = f.role(admin, dsn, "aet_tasks", "task_grants.sql", emit)
            scheduler = lab_env.live.dispatch["scheduler_role"](admin, dsn, tasks, emit)
            password = secrets.token_hex(24)
            admin.execute(
                sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(
                    sql.Literal(password)
                )
            )
            for grant in ("checkpoint", "model", "runner"):
                admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
            admin.execute("INSERT INTO queue_policy VALUES(1,1,true,20,1,'sandbox')")
            runner = make_conninfo(dsn, user="aet_runner", password=password)
            scope = Scope(1, 1, 1, 1)
            broker, route = connect_model(
                scope, mode, server, deepseek_key_file=deepseek_key_file
            )
            if member_copy:
                assert mode == "controlled"
                other = replace(route, scope=Scope(2, 1, 1, 2), ref=uuid4())
                secret = broker.authorize(route)
                broker = Broker(mode, [(route, secret), (other, secret)])
                publish(admin, scope, broker, other, context_limit=2048, tools=tools)
            expert = publish(
                admin, scope, broker, route, context_limit=2048, tools=tools
            )
            store = Store(storage["client"](), os.environ["TEST_P112_BUCKET"])
            with (
                lab_env.live.control(auth, tasks, emit) as base,
                lab_env.scheduler(scheduler, lease, 15) as login,
                psycopg.connect(runner, autocommit=True) as db,
            ):
                pool = Pool(
                    *login[:2],
                    pool=lab_env.POOL,
                    slot=uuid4(),
                    context="desktop-linux",
                    arch="amd64",
                    image=image,
                )
                yield (
                    admin,
                    db,
                    pool,
                    Gateway(broker, timeout=100),
                    store,
                    expert,
                    server,
                    base,
                    accounts,
                    services,
                )
    finally:
        lab_env.final()
        emit("pool_cleanup", containers=len(lab_env.boxes()))

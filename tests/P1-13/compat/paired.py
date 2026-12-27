"""Matched P1-11 controlled requests on one loopback peer and one isolated database."""

import asyncio
import cProfile
import hashlib
import importlib.util
import json
import os
import platform
import runpy
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from pstats import Stats
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
BASE = "40d5b7d"
ROUNDS = 6
FIELDS = ("total_ms", "first_ms", "provider_ms", "gateway_ms")


def emit(case, **fields):
    print(json.dumps(dict(case=case, **fields), default=str), flush=True)


def load_current(name):
    qualified = f"app.models.{name}"
    spec = importlib.util.spec_from_file_location(
        qualified, ROOT / "app/models" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified] = module
    spec.loader.exec_module(module)
    return module


def span(samples):
    return [min(samples), median(samples), max(samples)]


async def compare(run, archived):
    old_gateway, old_stream, old_broker = (
        sys.modules[f"app.models.{name}"] for name in ("gateway", "stream", "broker")
    )
    new_broker = load_current("broker")
    new_stream = load_current("stream")
    new_gateway = load_current("gateway")
    assert (
        old_gateway.Stream is old_stream.Stream
        and new_gateway.Stream is new_stream.Stream
    )
    assert (
        old_gateway.Broker is old_broker.Broker
        and new_gateway.Broker is new_broker.Broker
    )
    versions = {}
    for variant, folder in (("old", archived), ("new", ROOT)):
        versions[variant] = {
            name: hashlib.sha256(
                (folder / f"app/models/{name}.py").read_text("utf8").encode()
            ).hexdigest()
            for name in ("broker", "gateway", "stream")
        }
    emit(
        "environment",
        utc=datetime.now(UTC),
        base=BASE,
        python=platform.python_version(),
        os=platform.platform(),
        pid=os.getpid(),
        cores=os.cpu_count(),
        sources=versions,
        python_packages={
            m.__name__: m.__version__ for m in (run.agentscope, run.httpx, run.psycopg)
        },
    )
    # Only the packaged PostgreSQL binaries and their runtime directory live outside the archive.
    cluster_path = Path("tests/P1-04/cluster.py")
    assert (archived / cluster_path).read_text("utf8") == (
        ROOT / cluster_path
    ).read_text("utf8")
    cluster = runpy.run_path(str(ROOT / cluster_path))
    with (
        patch("lab.runpy.run_path", return_value=cluster),
        run.lab() as fixture,
        run.provider("A") as peer,
    ):
        admin, _, db = fixture
        migrations = admin.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        ).fetchall()
        assert [n for (n,) in migrations] == list(range(1, 8))
        route, key = run.control(peer, run.MEMBER)
        current_route = new_broker.Connection(**vars(route))
        brokers = {
            "old": old_broker.Broker("controlled", [(route, key)]),
            "new": new_broker.Broker("controlled", [(current_route, key)]),
        }
        assert brokers["old"].signature(route) == brokers["new"].signature(
            current_route
        )
        gateways = {"old": old_gateway.Gateway, "new": new_gateway.Gateway}
        preset = run.publish(admin, run.ADMIN, brokers["old"], route)
        session = run.start(*fixture, run.MEMBER, preset)
        grouped = {"old": [], "new": []}
        legacy_prompt = run.Prompt

        class SingleTurn(legacy_prompt):
            history: tuple = ()
            effort: str = "default"
            summary: str | None = None
            compact: bool = False

        async def sample(variant, phase, pair):
            run.Gateway = gateways[variant]
            run.Prompt = legacy_prompt if variant == "old" else SingleTurn
            step = len(peer.book) + 1
            events = []
            run.emit = lambda case, **fields: events.append((case, fields))
            result, times = await run.verify(
                admin, db, brokers[variant], session, step, "completed"
            )
            assert len(peer.book) == step
            post, response, ledger = events
            assert [post[0], response[0], ledger[0]] == ["http", "http", "gateway"]
            post, response, ledger = post[1], response[1], ledger[1]
            receipt = peer.book[-1]
            assert receipt["scenario"] == "ok" and receipt["authorized"]
            assert (
                receipt["gateway"]
                == post["gateway"]
                == response["gateway"]
                == str(ledger["db"][0])
            )
            assert (
                post["stage"] == "post"
                and response["stage"] == "response"
                and response["status"] == 200
            )
            assert response["provider"] == receipt["provider"] == ledger["db"][2]
            assert result.response.id == receipt["generation"] == ledger["db"][3]
            assert ledger["terminal"] and ledger["db"][4:7] == ("completed", 4, 2)
            assert len(ledger["ns"]) == 4 and result.response.content[0].text == "A."
            emit(
                "request",
                variant=variant,
                phase=phase,
                pair=pair,
                step=step,
                request_id=receipt["gateway"],
                provider_id=receipt["provider"],
                generation=receipt["generation"],
                ledger=ledger["db"],
                ns=ledger["ns"],
                http_status=response["status"],
                **times,
            )
            return times

        for variant in gateways:
            await sample(variant, "warmup", 0)
        for pair in range(1, ROUNDS + 1):
            order = ("old", "new") if pair % 2 else ("new", "old")
            for variant in order:
                batch = [await sample(variant, "measured", pair) for _ in range(5)]
                grouped[variant].append(
                    {k: median(row[k] for row in batch) for k in FIELDS}
                )
        for variant, batches in grouped.items():
            emit(
                "round_medians",
                variant=variant,
                batches=batches,
                range_median={k: span([row[k] for row in batches]) for k in FIELDS},
            )
        for variant in gateways:
            profiler = cProfile.Profile()
            with profiler:
                await sample(variant, "profile", 0)
            sql = [
                (fn, row)
                for fn, row in Stats(profiler).stats.items()
                if "psycopg" in fn[0]
                and fn[2] == "execute"
                and fn[0].endswith("connection.py")
            ]
            emit(
                "profile",
                variant=variant,
                sql_calls=sum(row[1] for _, row in sql),
                sql_cumulative_ms=sum(row[3] for _, row in sql) * 1000,
            )
        count = admin.execute(
            "SELECT count(*) FROM model_call WHERE outcome='completed'"
        ).fetchone()[0]
        assert count == len(peer.book) == 10 * ROUNDS + 4
        assert all(
            len({r[field] for r in peer.book}) == count
            for field in ("gateway", "generation", "provider")
        )
    emit(
        "PASS",
        ledger_rows=count,
        posts=count,
        measured_per_version=5 * ROUNDS,
        shutdown=True,
    )


def main():
    assert __debug__
    with TemporaryDirectory() as directory:
        archived = Path(directory)
        bundle = archived / "base.zip"
        subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "archive",
                "--format=zip",
                "-o",
                str(bundle),
                BASE,
                "app",
                "contracts",
                "db",
                "tests/P1-04/cluster.py",
                "tests/P1-11",
            ],
            check=True,
        )
        with ZipFile(bundle) as z:
            z.extractall(archived)
        sys.path[:0] = [str(archived), str(archived / "tests/P1-11")]
        import run

        assert Path(run.Gateway.call.__code__.co_filename).is_relative_to(archived)
        asyncio.run(compare(run, archived))


if __name__ == "__main__":
    main()

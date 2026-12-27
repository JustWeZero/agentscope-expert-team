"""Matched controlled requests on one loopback peer, each version on its own schema."""

import asyncio
import cProfile
import hashlib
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
sys.path.insert(0, str(ROOT))

from tests.migration_checks import migration_names

BASE = "40d5b7d"
ROUNDS = 6
FIELDS = ("total_ms", "first_ms", "provider_ms", "gateway_ms")


def emit(case, **fields):
    print(json.dumps(dict(case=case, **fields), default=str), flush=True)


def load_runner(folder):
    # Keep each gateway paired with the contracts, fixtures and migrations it shipped.
    for name in tuple(sys.modules):
        if name.split(".")[0] in {"app", "contracts", "lab", "peer", "run"}:
            del sys.modules[name]
    sys.path[:0] = [str(folder), str(folder / "tests/P1-11")]
    import run

    assert Path(run.Gateway.call.__code__.co_filename).is_relative_to(folder)
    return run


def span(samples):
    return [min(samples), median(samples), max(samples)]


async def compare(archived):
    old = load_runner(archived)
    new = load_runner(ROOT)
    runners = {"old": old, "new": new}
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
            m.__name__: m.__version__ for m in (new.agentscope, new.httpx, new.psycopg)
        },
    )
    # Only the packaged PostgreSQL binaries and their runtime directory live outside the archive.
    cluster_path = Path("tests/P1-04/cluster.py")
    assert (archived / cluster_path).read_text("utf8") == (
        ROOT / cluster_path
    ).read_text("utf8")
    cluster = runpy.run_path(str(ROOT / cluster_path))
    launch = subprocess.run

    def separate_logs(command, **kwargs):
        # Windows pg_ctl opens the log exclusively. Keep it in the temporary cluster.
        if Path(command[0]).name == "pg_ctl.exe" and "-l" in command:
            data = Path(command[command.index("-D") + 1])
            command[command.index("-l") + 1] = data.parent / "server.log"
        return launch(command, **kwargs)

    with (
        patch("lab.runpy.run_path", return_value=cluster),
        patch("subprocess.run", separate_logs),
        old.lab() as baseline,
        new.lab() as candidate,
        old.provider("A") as peer,
    ):
        fixtures = {"old": baseline, "new": candidate}
        route, key = old.control(peer, old.MEMBER)
        routes = {
            "old": route,
            "new": new.Connection(**(vars(route) | {"scope": new.MEMBER})),
        }
        grouped = {"old": [], "new": []}
        brokers, sessions = {}, {}
        for variant, run in runners.items():
            fixture = fixtures[variant]
            folder = archived if variant == "old" else ROOT
            expected = migration_names(folder / "db/migrations")
            if variant == "old":
                assert len(expected) == 7
            history = fixture[0].execute(
                "SELECT version, filename FROM schema_migrations ORDER BY version"
            ).fetchall()
            assert history == list(enumerate(expected, 1))
            r = routes[variant]
            broker = brokers[variant] = run.Broker("controlled", [(r, key)])
            preset = run.publish(fixture[0], run.ADMIN, broker, r)
            sessions[variant] = run.start(*fixture, run.MEMBER, preset)
        assert brokers["old"].signature(route) == brokers["new"].signature(
            routes["new"]
        )

        async def sample(variant, phase, pair):
            run = runners[variant]
            admin, _, db = fixtures[variant]
            step = len(peer.book) + 1
            events = []
            run.emit = lambda case, **fields: events.append((case, fields))
            result, times = await run.verify(
                admin, db, brokers[variant], sessions[variant], step, "completed"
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

        for variant in runners:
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
        for variant in runners:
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
        count = sum(
            admin.execute(
                "SELECT count(*) FROM model_call WHERE outcome='completed'"
            ).fetchone()[0]
            for admin, _, _ in fixtures.values()
        )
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
        asyncio.run(compare(archived))


if __name__ == "__main__":
    main()

"""Replay the original P1-15a sample through the frozen 0012 writer."""

import asyncio
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-11")]
from peer import MODEL, provider

from app.models.broker import Broker, Connection
from app.models.gateway import Gateway
from app.storage import Scope, migrate
from contracts.models import Prompt
from contracts.worker import Ticket

LAB = runpy.run_path(str(ROOT / "tests/P1-12/lab.py"))
RELEASE = "f86c3771c376e924c80c09714c8487ac78bd6a31"
WRITER = """
import json, os, sys, runpy
from uuid import UUID
import psycopg
globals().update(runpy.run_path("tests/P1-15/upgrade.py"))
data = json.load(sys.stdin)
route = Connection(ADMIN,UUID(data["ref"]),"fixture",MODEL,"controlled",data["endpoint"],UUID(data["version"]))
broker = Broker("controlled",[(route,SecretStr(data["secret"]))])
with psycopg.connect(host="127.0.0.1",port=os.environ["TEST_PG"],user="postgres",dbname="postgres",
                     password=os.environ["POSTGRES_PASSWORD"],autocommit=True) as db:
    db.execute("CREATE ROLE aet_tasks; CREATE ROLE aet_scheduler; CREATE ROLE aet_runner")
    cases = legacy(db,broker,route)
    print(json.dumps({k:v.model_dump(mode="json") for k,v in cases.items()}))
"""


def seed(route, peer):
    archive = subprocess.check_output(
        [
            "git",
            "archive",
            RELEASE,
            "app",
            "contracts",
            "db",
            "tests/P1-04/cluster.py",
            "tests/P1-11",
            "tests/P1-15/upgrade.py",
        ],
        cwd=ROOT,
    )
    with (
        TemporaryDirectory() as temp,
        tarfile.open(fileobj=io.BytesIO(archive)) as files,
    ):
        files.extractall(temp, filter="data")
        raw = subprocess.check_output(
            [sys.executable, "-B", "-c", WRITER],
            cwd=temp,
            text=True,
            input=json.dumps(
                {
                    "ref": str(route.ref),
                    "version": str(route.credential_version),
                    "endpoint": route.endpoint,
                    "secret": peer.secret,
                }
            ),
        )
        return {
            name: Ticket.model_validate_json(json.dumps(value))
            for name, value in json.loads(raw).items()
        }


def run():
    if not __debug__:
        raise RuntimeError("assertions required")
    with LAB["cluster"](storage=False), LAB["db"]() as db, provider("fixture") as peer:
        from cli import command

        route = Connection(
            Scope(1, 1, 1, 1),
            uuid4(),
            "fixture",
            MODEL,
            "controlled",
            peer.endpoint,
            uuid4(),
        )
        gateway = Gateway(Broker("controlled", [(route, SecretStr(peer.secret))]))
        tickets = seed(route, peer)
        os.environ["TASK_ADMISSION_OPEN"] = "0"
        old = command("inventory")[1][0]
        assert old["schema"] == 12 and "execution_wait" in old["missing"]
        assert old["tables"]["model_call"][0] == 9
        with TemporaryDirectory() as tmp:
            for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:89]:
                shutil.copy(path, tmp)
            with patch.object(migrate, "MIGRATIONS", Path(tmp)):
                db.execute("""
                    CREATE FUNCTION stop_cursors() RETURNS event_trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        IF to_regclass('question') IS NOT NULL THEN
                            RAISE EXCEPTION 'stop cursor backfill' USING ERRCODE='P6025';
                        END IF;
                    END $$;
                    CREATE EVENT TRIGGER stop_cursors ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
                        EXECUTE FUNCTION stop_cursors()
                """)
                try:
                    migrate.migrate(db)
                    raise AssertionError("fault did not abort 0025")
                except psycopg.Error as error:
                    assert error.sqlstate == "P6025", error.sqlstate
                assert command("inventory")[1] == [old]
                db.execute(
                    "DROP EVENT TRIGGER stop_cursors; DROP FUNCTION stop_cursors()"
                )
                assert migrate.migrate(db)[-1] == "0089_team_execution.sql"
                assert migrate.migrate(db) == []
        assert db.execute("""
            SELECT count(*) FROM event WHERE kind LIKE 'context.compact%' AND request_id IS NULL
        """).fetchone() == (2,)
        try:
            db.execute("""
                INSERT INTO event(scope_id,task_id,attempt_no,lease_epoch,kind)
                VALUES(1,2,1,1,'context.compacting')
            """)
            raise AssertionError(
                "accepted missing request ID on a new compression event"
            )
        except psycopg.errors.CheckViolation as error:
            assert error.diag.constraint_name == "compression_request"
        LAB["emit"](
            "X50-event",
            aborted="P6025",
            legacy_null_links=2,
            new_missing_id_rejected=True,
        )
        expected = command("inventory")[1][0]["tables"]
        for phase in ("source", "apply", "rollback"):
            if phase == "apply":
                assert migrate.migrate(db) == ["0090_workspace_upgrade.sql", "0091_model_disclosure.sql"]
            if phase != "source":
                command(phase, "--workspace", 1)
            assert command("inventory")[1][0]["tables"] == expected
            assert db.execute("""
                SELECT m.task_id,m.input_tokens,m.output_tokens,m.purpose FROM model_call m
                JOIN expert_output o ON m.request_id=o.final_request_id ORDER BY 1
            """).fetchall() == [(1, 11, 2, "initial"), (2, 22, 3, "initial")]
            assert db.execute("""
                SELECT sum(input_tokens),sum(output_tokens),count(*) FROM model_call WHERE task_id=2
            """).fetchone() == (97, 12, 3)
            for outcome in ("sending", "transport_unknown"):
                ticket = tickets[outcome]
                prompt = Prompt(
                    step_no=1, request_no=1, purpose="initial", message=outcome
                )
                result = asyncio.run(
                    gateway.call(db, ticket.holder, ticket, prompt, lambda _: None)
                )
                assert result.outcome == "ledger_conflict", result.outcome
                assert db.execute(
                    "SELECT outcome,retry_safe FROM model_call WHERE request_id=%s",
                    (result.request_id,),
                ).fetchone() == (outcome, False)
            assert not peer.book
            LAB["emit"](
                "X50-legacy",
                phase=phase,
                requests=9,
                final_references=2,
                usage=[97, 12],
                replay_posts=0,
                fixture=RELEASE,
            )
        ticket = tickets["control"]
        prompt = Prompt(step_no=1, request_no=1, purpose="initial", message="control")
        db.execute(
            """
            INSERT INTO step(scope_id,task_id,attempt_no,call_path,step_no,input_hash)
            VALUES(1,%s,1,'root',1,%s)
        """,
            (int(ticket.offer.message.task_id), prompt.input_hash()),
        )
        result = asyncio.run(
            gateway.call(db, ticket.holder, ticket, prompt, lambda _: None)
        )
        assert result.outcome == "completed" and len(peer.book) == 1
        LAB["emit"]("X50-control", posts=1)


if __name__ == "__main__":
    run()

"""Use independent owners, immutable releases and the actual restricted runner role."""

import json
import secrets
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-11")]
from lab import ADMIN, MEMBER, lab

from app.catalog.presets import publish
from app.models.broker import Broker, Connection
from app.storage import scoped
from app.tools import Denied, validate, visible
from contracts.tools import ReadTool


def run():
    with lab() as (admin, tasks, service):
        key = secrets.token_hex(24)
        admin.execute(
            sql.SQL("CREATE ROLE aet_runner LOGIN PASSWORD {}").format(sql.Literal(key))
        )
        for grant in ("checkpoint", "runner"):
            admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))

        def release(scope, target):
            route = Connection(scope, uuid4(), "fixture", "fixed", "deterministic")
            broker = Broker("deterministic", [(route, None)])
            definition = ReadTool(
                name="read_record",
                description="Scoped",
                object_id=target,
                fields=("field",),
            )
            return publish(
                admin,
                ADMIN,
                broker,
                route,
                tools=[(definition, {"field": secrets.token_hex(8)})],
                context_limit=2048,
            )

        first = release(ADMIN, "lab")
        other = release(MEMBER, "private")
        second = release(ADMIN, "new")
        with psycopg.connect(
            service.info.dsn, user="aet_runner", password=key, autocommit=True
        ) as db:
            with scoped(db, ADMIN):
                old = visible(db, ADMIN, first)["read_record"]
                new = visible(db, ADMIN, second)["read_record"]
                assert (
                    old.id == new.id
                    and old.version == 1
                    and new.version == 2
                    and old.source != new.source
                )
                assert not visible(db, MEMBER, other)
                assert db.execute(
                    "SELECT DISTINCT scope_id FROM read_record"
                ).fetchall() == [(1,)]
                for target in ("private", "new"):
                    try:
                        validate(
                            old,
                            {
                                "function": {
                                    "name": "read_record",
                                    "arguments": json.dumps(
                                        {"object_id": target, "field": "field"}
                                    ),
                                }
                            },
                        )
                    except Denied:
                        continue
                    raise AssertionError("wrong target")
                assert not db.execute(
                    "SELECT has_table_privilege('read_record','INSERT,UPDATE,DELETE')"
                ).fetchone()[0]
            with scoped(db, MEMBER):
                assert (
                    visible(db, MEMBER, other)["read_record"].tool.object_id
                    == "private"
                )
                assert db.execute(
                    "SELECT DISTINCT scope_id FROM read_record"
                ).fetchall() == [(2,)]
            admin.execute(
                "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE scope_id=1 AND resource_id=%s AND version=1",
                (old.id,),
            )
            with scoped(db, ADMIN):
                assert not visible(db, ADMIN, first) and visible(db, ADMIN, second) == {
                    "read_record": new
                }
            with scoped(tasks, ADMIN):
                assert all(
                    not tasks.execute(
                        "SELECT has_table_privilege(%s,'SELECT')", (table,)
                    ).fetchone()[0]
                    for table in (
                        "tool_call",
                        "tool_display",
                        "read_record",
                        "execution_budget",
                        "preset_tool",
                    )
                )
    print(
        json.dumps(
            {
                "case": "PASS",
                "scopes": 2,
                "versions": 2,
                "revoked_old": True,
                "wrong_target_reads": 0,
                "runner_record_writes": False,
                "api_private_tables": False,
            }
        )
    )


if __name__ == "__main__":
    run()

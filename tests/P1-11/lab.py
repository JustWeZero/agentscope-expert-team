"""Real ephemeral PostgreSQL, restricted service roles, direct Sandbox tickets."""

import runpy
import secrets
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql

from app.scheduler import queue
from app.storage import Scope, migrate, scoped
from app.tasks.commands import submit
from contracts.models import Prompt
from contracts.tasks import Submit

ROOT = Path(__file__).resolve().parents[2]
ADMIN = Scope(1, 1, 1, 1)
MEMBER = Scope(2, 1, 1, 2)


def upgrade(db):
    with TemporaryDirectory() as tmp:
        for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:6]:
            (Path(tmp) / path.name).write_bytes(path.read_bytes())
        with patch.object(migrate, "MIGRATIONS", Path(tmp)):
            assert len(migrate.migrate(db)) == 6
    db.execute("""
      CREATE FUNCTION abort_models() RETURNS event_trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'abort'; END $$;
      CREATE EVENT TRIGGER abort_models ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
      EXECUTE FUNCTION abort_models()""")
    try:
        migrate.migrate(db)
        raise AssertionError("migration interruption")
    except psycopg.errors.RaiseException:
        assert db.execute(
            "SELECT max(version),to_regclass('model_binding') FROM schema_migrations"
        ).fetchone() == (6, None)
    db.execute("DROP EVENT TRIGGER abort_models; DROP FUNCTION abort_models()")
    assert migrate.migrate(db) == [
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
    ]
    assert migrate.migrate(db) == []


@contextmanager
def lab():
    cluster = runpy.run_path(str(ROOT / "tests/P1-04/cluster.py"))["cluster"]
    with cluster() as config, psycopg.connect(**config, autocommit=True) as admin:
        upgrade(admin)
        admin.execute("""
         INSERT INTO organization DEFAULT VALUES;
         INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
         INSERT INTO workspace(org_id,kind) VALUES(1,'public');
         INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1),(1,1,2);
         INSERT INTO queue_policy VALUES(1,1,true,50,50,'sandbox')
        """)

        def role(name, *grants):
            password = secrets.token_urlsafe(32)
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(name), sql.Literal(password)
                )
            )
            for grant in grants:
                admin.execute((ROOT / f"db/{grant}_grants.sql").read_text("utf8"))
            return psycopg.connect(
                **dict(config, user=name, password=password), autocommit=True
            )

        with (
            role("aet_tasks", "task") as task,
            role("aet_scheduler", "scheduler", "model") as scheduler,
        ):
            yield admin, task, scheduler


def slot(admin):
    holder = uuid4()
    admin.execute(
        """
       INSERT INTO executor VALUES(%s,sha256(%s),1,'direct','sandbox',
         clock_timestamp()+interval '3 minutes',gen_random_uuid(),gen_random_uuid(),true)""",
        (holder, secrets.token_bytes(32)),
    )
    return holder


def start(admin, task, scheduler, scope, expert, *, duration=120):
    holder = slot(admin)
    with scoped(task, scope):
        submit(
            task,
            scope.scope_id,
            Submit(
                command="submit",
                resource_id=str(expert.resource_id),
                version=expert.version,
                message="synthetic",
            ),
            uuid4().hex,
            True,
        )
    offer = queue.scan(scheduler, holder)
    assert offer and offer.message.binding_ref == expert.binding_ref
    ticket = queue.claim(scheduler, holder, offer, timedelta(seconds=duration))
    assert ticket and queue.apply(scheduler, holder, ticket, "start")
    return holder, ticket


def probe(admin, session, request_no, message="Reply OK.", *, begin=True):
    """Each independent protocol probe has its own first step, without a predecessor."""
    prompt = Prompt(
        step_no=1,
        call_path=f"probe-{request_no}",
        request_no=request_no,
        purpose="initial",
        message=message,
    )
    if begin:
        msg = session[1].offer.message
        admin.execute(
            """INSERT INTO step(scope_id,task_id,attempt_no,call_path,step_no,input_hash)
               VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                int(msg.scope_id),
                int(msg.task_id),
                msg.attempt_no,
                prompt.call_path,
                prompt.step_no,
                prompt.input_hash(),
            ),
        )
    return prompt

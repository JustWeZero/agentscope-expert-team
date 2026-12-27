"""Verify the 0004 to 0005 upgrade against a populated probe registry."""

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from lab_env import OUT, emit
from psycopg.conninfo import make_conninfo

from app.storage import migrate


def upgrade(control, dsn):
    control.execute("CREATE DATABASE p110_upgrade TEMPLATE template0")
    url = make_conninfo(dsn, dbname="p110_upgrade")
    with psycopg.connect(url, autocommit=True) as db:
        original = migrate.MIGRATIONS
        with TemporaryDirectory(dir=OUT) as temp:
            for f in sorted(original.glob("*.sql"))[:4]:
                shutil.copyfile(f, Path(temp) / f.name)
            try:
                migrate.MIGRATIONS = Path(temp)
                assert len(migrate.migrate(db)) == 4
            finally:
                migrate.MIGRATIONS = original
        db.execute("""INSERT INTO executor VALUES(gen_random_uuid(),sha256('probe'),1,'direct','probe',clock_timestamp()+interval '1 minute');
          CREATE FUNCTION abort_sandbox() RETURNS event_trigger LANGUAGE plpgsql AS $$
          BEGIN RAISE EXCEPTION 'interrupted'; END $$;
          CREATE EVENT TRIGGER abort_sandbox ON ddl_command_end WHEN TAG IN ('CREATE FUNCTION') EXECUTE FUNCTION abort_sandbox()""")
        try:
            migrate.migrate(db)
            raise AssertionError("missing DDL interruption")
        except psycopg.errors.RaiseException as exc:
            row = db.execute("""SELECT max(version), (SELECT count(*) FROM information_schema.columns
                WHERE table_name='executor' AND column_name IN ('pool_id','slot_id')) FROM schema_migrations""").fetchone()
            assert row == (4, 0)
            emit("upgrade_rollback", sqlstate=exc.sqlstate, version_and_new_columns=row)
        db.execute("DROP EVENT TRIGGER abort_sandbox; DROP FUNCTION abort_sandbox()")
        applied = migrate.migrate(db)
        assert applied[0] == "0005_sandbox.sql" and migrate.migrate(db) == []
        retained = db.execute(
            "SELECT isolation,pool_id,slot_id FROM executor"
        ).fetchall()
        assert retained == [("probe", None, None)]
        try:
            db.execute(
                "INSERT INTO executor VALUES(gen_random_uuid(),sha256('bad'),1,'direct','sandbox',now())"
            )
            raise AssertionError("unbound sandbox")
        except psycopg.errors.CheckViolation as exc:
            emit(
                "upgrade",
                applied=applied,
                retained=retained,
                rerun=[],
                unbound=exc.sqlstate,
            )

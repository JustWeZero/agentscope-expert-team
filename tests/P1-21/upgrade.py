"""Upgrade a populated pre-variable release and compare the old settings."""

import os
import secrets
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P1-06")]
from cluster import cluster
from app import identity, preferences
from app.storage import migrate
from tests.migration_checks import migration_names


def run():
    assert __debug__
    source = migrate.MIGRATIONS
    files = migration_names(source)
    target = next(name for name in files if name.endswith("_variables.sql"))
    previous = files[: files.index(target)]
    key = secrets.token_urlsafe(24)
    with (
        TemporaryDirectory() as temp,
        cluster() as dsn,
        psycopg.connect(dsn, autocommit=True) as db,
        patch.dict(os.environ, SETUP_KEY=key),
    ):
        staged = Path(temp)
        for name in previous:
            (staged / name).write_bytes((source / name).read_bytes())
        with patch.object(migrate, "MIGRATIONS", staged):
            assert migrate.migrate(db) == previous
        owner, _ = identity.setup(db, "fixture@example.test", "FixturePass123", key, "")
        preferences.write(db, lambda: owner, preferences.Preferences(send_mode="ctrl_enter"))
        preferences.write(db, lambda: owner, preferences.CreatePrompt(
            scope="preset", name="fixture", body="Keep this reusable prompt",
        ))
        with db.transaction():
            settings = preferences.read(db, owner)
        changes = db.execute("SELECT operation,outcome FROM management_event ORDER BY event_id").fetchall()
        assert migrate.migrate(db) == files[len(previous):]
        assert migrate.migrate(db) == []
        with db.transaction():
            assert preferences.read(db, owner) == settings
        assert db.execute("SELECT operation,outcome FROM management_event ORDER BY event_id").fetchall() == changes
        assert db.execute("SELECT count(*) FROM runtime_variable").fetchone() == (0,)
    print(f"PASS {previous[-1]} -> {files[-1]}, retained settings, audit and migration replay")


if __name__ == "__main__":
    run()

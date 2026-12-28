"""Check the actual service roles against fresh credentials and membership changes."""

import json
import os
import secrets
import sys
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest

from app.connectors.security import SecurityError, check, store
from app.storage import Scope, migrate, scoped

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests/P1-06"))
from cluster import cluster


def verify(db, endpoint):
    migrate.migrate(db)
    db.execute("""
        CREATE ROLE aet_identity;
        CREATE ROLE aet_scheduler;
        CREATE ROLE aet_runner;
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id) VALUES (1),(1);
        INSERT INTO workspace(org_id,kind) VALUES (1,'public'),(1,'shared');
        INSERT INTO membership(org_id,workspace_id,principal_id,is_admin)
            VALUES (1,1,1,true),(1,1,2,false),(1,2,2,true);
    """)
    for role in ("identity", "scheduler", "checkpoint", "model", "runner"):
        db.execute((ROOT / f"db/{role}_grants.sql").read_text("utf8"))
    admin, member, other = Scope(1, 1, 1, 1), Scope(2, 1, 1, 2), Scope(3, 1, 2, 2)
    db.execute("SET ROLE aet_identity")
    with scoped(db, admin):
        private = store(db, admin, endpoint, secrets.token_hex(24))
        service = store(db, admin, endpoint, secrets.token_hex(24), shared=True)
    with scoped(db, member):
        with pytest.raises(SecurityError):
            store(db, member, endpoint, secrets.token_hex(24), shared=True)
        personal = store(db, member, endpoint, secrets.token_hex(24))
        cid = db.execute(
            """INSERT INTO mcp_connection(org_id,workspace_id,scope_id,name,draft,report)
               VALUES (1,1,2,'private','{}','{}') RETURNING id"""
        ).fetchone()[0]
        db.execute(
            """INSERT INTO mcp_publication(connection_id,version,org_id,workspace_id,scope_id,name,draft,report)
               SELECT id,1,org_id,workspace_id,scope_id,name,draft,report FROM mcp_connection WHERE id=%s""",
            (cid,),
        )
        db.execute("""INSERT INTO mcp_receipt VALUES (2,sha256('key'),sha256('body'),'{"pending":true}')""")
        db.execute("""UPDATE mcp_receipt SET response='{"value":1}' WHERE scope_id=2""")
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            db.execute("""UPDATE mcp_receipt SET response='{}' WHERE scope_id=2""")
    db.execute("SET ROLE aet_runner")
    with scoped(db, admin):
        assert not db.execute("SELECT lock_mcp_publication(%s,1)", (cid,)).fetchone()[0]
        assert db.execute("SELECT count(*) FROM mcp_publication").fetchone() == (0,)
    with scoped(db, member):
        assert db.execute("SELECT lock_mcp_publication(%s,1)", (cid,)).fetchone()[0]
        assert check(db, member, endpoint, service, 1, shared=True)
        assert check(db, member, endpoint, personal, 1)
        for cid, shared in [(private, False), (service, False), (personal, True)]:
            with pytest.raises(SecurityError):
                check(db, member, endpoint, cid, 1, shared=shared)
        assert db.execute("SELECT count(*) FROM mcp_credential").fetchone() == (2,)
    with scoped(db, other):
        assert db.execute("SELECT count(*) FROM mcp_credential").fetchone() == (0,)
        with pytest.raises(SecurityError):
            check(db, other, endpoint, service, 1, shared=True)
    db.execute("RESET ROLE")
    db.execute("UPDATE mcp_publication SET disabled_at=clock_timestamp() WHERE connection_id=%s", (cid,))
    db.execute("SET ROLE aet_runner")
    with scoped(db, member):
        assert not db.execute("SELECT lock_mcp_publication(%s,1)", (cid,)).fetchone()[0]
    db.execute("RESET ROLE")
    db.execute("UPDATE membership SET enabled=false WHERE scope_id=2")
    db.execute("SET ROLE aet_runner")
    with pytest.raises(PermissionError), scoped(db, member):
        raise AssertionError("revoked scope entered")
    print(json.dumps({"case": "credential_roles", "member_visible": 2, "other_visible": 0,
                      "revoked": "denied", "wrong_owner_or_kind": 3, "status": "PASS"}))


if __name__ == "__main__":
    endpoint = "http://127.0.0.1:8765/mcp"
    with cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db, patch.dict(
        os.environ, AET_MCP_ENDPOINTS=endpoint, AET_MASTER_KEY=secrets.token_hex(32)
    ):
        verify(db, endpoint)

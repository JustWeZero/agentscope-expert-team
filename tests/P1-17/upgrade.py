"""Preserve existing accounts, active sessions and membership scopes across 0020."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg

from support import lab
from app import identity


def verify():
    migrate = lab.migrate
    with lab.cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        with TemporaryDirectory() as previous:
            for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:19]:
                (Path(previous) / path.name).write_bytes(path.read_bytes())
            with patch.object(migrate, "MIGRATIONS", Path(previous)):
                assert len(migrate.migrate(db)) == 19
        db.execute("""
            INSERT INTO organization DEFAULT VALUES;
            INSERT INTO principal(org_id,is_owner,is_admin) VALUES (1,true,false),(1,false,true);
            INSERT INTO workspace(org_id,kind,personal_owner)
                VALUES (1,'public',NULL),(1,'personal',1),(1,'personal',2);
            INSERT INTO membership(org_id,workspace_id,principal_id)
                VALUES (1,1,1),(1,1,2),(1,2,1),(1,3,2);
            INSERT INTO local_account
                SELECT 1,principal_id,principal_id||'@example.test',repeat('s',16)::bytea,
                       repeat('h',32)::bytea,principal_id+1 FROM principal;
            INSERT INTO login_session(token_hash,org_id,principal_id,workspace_id)
                SELECT sha256(email::bytea),1,principal_id,last_workspace_id FROM local_account
        """)
        assert migrate.migrate(db)[0] == "0020_spaces.sql"
        assert migrate.migrate(db) == []
        auth = lab.role(db, dsn, "aet_identity", "identity_grants.sql")
        with psycopg.connect(auth, autocommit=True) as service:
            for person, role, managed in [(1, "owner", ["1"]), (2, "admin", [])]:
                user = identity.authenticate(service, f"{person}@example.test")
                assert user.role == role and user.public()["managed_workspace_ids"] == managed
                assert user.scope.workspace_id == person + 1
                assert user.scope.scope_id == person + 2
            assert not service.execute("""
                SELECT has_table_privilege('membership','SELECT')
                    OR has_table_privilege('conversation','SELECT')
                    OR has_column_privilege('principal','is_admin','UPDATE')
                    OR has_column_privilege('space_invitation','expires_at','UPDATE')
            """).fetchone()[0]
        print("PASS 0019 to 0020, rerun, owner and admin, two personal scopes, sessions, grants")


if __name__ == "__main__":
    verify()

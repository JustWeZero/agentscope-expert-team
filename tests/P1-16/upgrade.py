"""Exercise the 0015 to 0016 upgrade in a new disposable database."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import psycopg

from lab import cluster, migrate, role


def check():
    with cluster.cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        with TemporaryDirectory() as previous:
            for path in sorted(migrate.MIGRATIONS.glob("*.sql"))[:15]:
                (Path(previous) / path.name).write_bytes(path.read_bytes())
            with patch.object(migrate, "MIGRATIONS", Path(previous)):
                assert len(migrate.migrate(db)) == 15
        db.execute("""
            INSERT INTO organization DEFAULT VALUES;
            INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
            INSERT INTO workspace(org_id,kind) VALUES(1,'public');
            INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1),(1,1,2);
            INSERT INTO local_account SELECT 1,principal_id,principal_id||'@example.test',
                repeat('s',16)::bytea,repeat('h',32)::bytea,1 FROM principal;
        """)
        assert migrate.migrate(db)[0] == "0016_registration.sql"
        assert migrate.migrate(db) == []
        auth = role(db, dsn, "aet_identity", "identity_grants.sql")
        with psycopg.connect(auth, autocommit=True) as service:
            assert service.execute("""
                SELECT registration_mode, is_owner, is_admin FROM organization
                JOIN principal USING(org_id) ORDER BY principal_id
            """).fetchall() == [("closed", True, False), ("closed", False, False)]
            result = service.execute("""
                INSERT INTO registration_invitation(token_hash,org_id,issued_by,email,role)
                    VALUES (repeat('i',32)::bytea,1,1,'2@example.test','member')
                RETURNING extract(epoch FROM expires_at-issued_at)
            """).fetchone()
            assert result == (86400,)
            redeem = "UPDATE registration_invitation SET redeemed_by=%s"
            try:
                service.execute(redeem, (1,))
            except psycopg.errors.CheckViolation:
                pass
            else:
                raise AssertionError("owner redeemed another user's invitation")
            service.execute(redeem, (2,))
            try:
                service.execute(redeem, (2,))
            except psycopg.errors.CheckViolation:
                pass
            else:
                raise AssertionError("invitation reused")
            assert service.execute("""
                SELECT redeemed_by FROM registration_invitation WHERE redeemed_at IS NOT NULL
            """).fetchall() == [(2,)]
            assert not service.execute("""
                SELECT has_column_privilege('registration_invitation','expires_at','UPDATE')
                    OR has_column_privilege('principal','is_admin','UPDATE')
                    OR has_table_privilege('membership','SELECT')
            """).fetchone()[0]


if __name__ == "__main__":
    assert __debug__
    check()
    print("PASS upgrade, defaults, expiry, binding, single redemption, grants, shutdown")

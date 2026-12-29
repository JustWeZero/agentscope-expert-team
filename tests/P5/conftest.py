import runpy
from pathlib import Path

import psycopg
import pytest

from app.storage.migrate import migrate

ROOT = Path(__file__).resolve().parents[2]
cluster = runpy.run_path(str(ROOT / "tests/P1-06/cluster.py"))["cluster"]


@pytest.fixture(scope="module")
def database():
    with cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        migrate(db)
        db.execute("CREATE ROLE aet_tasks")
        db.execute((ROOT / "db/task_grants.sql").read_text("utf-8"))
        db.execute("""
            INSERT INTO organization DEFAULT VALUES;
            INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false),(1,false);
            INSERT INTO workspace(org_id,kind) VALUES (1,'public'),(1,'shared');
            INSERT INTO membership(org_id,workspace_id,principal_id,is_admin)
              VALUES (1,1,1,true),(1,1,2,false),(1,1,3,false),(1,2,2,false);
            INSERT INTO resource(scope_id,kind,name) VALUES
              (2,'agent','native'),(2,'model','model'),(2,'tool','start_job'),(2,'connection','mcp'),(2,'tool','read_job');
            INSERT INTO resource_version(scope_id,resource_id,version,content_hash,binding_ref)
              SELECT scope_id,resource_id,1,sha256(convert_to(name,'UTF8')),gen_random_uuid() FROM resource;
            INSERT INTO model_binding(scope_id,resource_id,version,binding_ref,model_id,model_version,mode)
              SELECT 2,1,1,binding_ref,2,1,'live' FROM resource_version WHERE resource_id=1;
            INSERT INTO conversation(scope_id) VALUES (2);
            INSERT INTO root_task(scope_id,conversation_id) VALUES (2,1);
            INSERT INTO revision(scope_id,root_id,revision_no,input_hash) VALUES (2,1,1,sha256('input'));
            INSERT INTO task(scope_id,root_id,revision_no,resource_id,version) VALUES (2,1,1,1,1);
            INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (2,1,1);
        """)

        def connect(_="TASK_DATABASE_URL"):
            conn = psycopg.connect(dsn, autocommit=True)
            conn.execute("SET ROLE aet_tasks")
            return conn

        yield db, connect

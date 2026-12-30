"""Exercise usage pagination against an isolated copy of the personal usage view."""

import runpy
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from app.storage.migrate import migrate
from app.usage import report


def exercise(db):
    db.execute("""
        CREATE TEMP TABLE personal_usage AS SELECT * FROM public.personal_usage WITH NO DATA;
        INSERT INTO personal_usage(root_id,task_id,resource_id,version,attempt_no,revision_no,state,
            trial,sent,retry_safe,purpose,estimated,input_tokens,output_tokens,cached_tokens,reasoning_tokens,finished_at)
        SELECT id,id,1,1,1,1,state,false,sent,safe,'initial',false,i,o,c,r,now() FROM (VALUES
            (1,'done',true,false,69,60,0,NULL),
            (2,'done',true,false,164,81,64,0),
            (3,'done',true,false,122,18,NULL,NULL),
            (4,'done',true,false,274,11,64,0),
            (5,'cancelled',false,NULL,NULL,NULL,NULL,NULL)
        ) rows(id,state,sent,safe,i,o,c,r);
    """)
    total = report(db, False, 0)["total"]
    assert total["calls"] == 4 and total["reported_tokens"] == 799
    assert total["input_tokens"] is None and total["missing_attempts"] == 1
    assert total["latest_missing"] == "5"
    assert total["subtotal"]["input_tokens"] == 629
    assert total["subtotal"]["output_tokens"] == 170
    assert total["subtotal"]["cached_tokens"] == 128
    assert total["subtotal"]["reasoning_tokens"] == 0
    db.execute("""
        INSERT INTO personal_usage(root_id,task_id,resource_id,version,attempt_no,revision_no,state,
            trial,sent,retry_safe,purpose,estimated,input_tokens,output_tokens,finished_at)
        SELECT id,id,1,1,1,1,'done',false,true,false,'initial',false,
            CASE WHEN id=6 THEN 0 END,CASE WHEN id=6 THEN 0 END,CASE WHEN id<>30 THEN now() END
        FROM generate_series(6,30) id
    """)
    page = report(db, False, 0)
    assert page["has_more"] and page["total"] == report(db, False, 25)["total"]
    assert page["total"]["subtotal"] == total["subtotal"]
    assert page["total"]["unknown"] == 24 and page["total"]["in_progress"] == 1
    assert report(db, False, 0, root=6)["total"]["subtotal"]["input_tokens"] == 0
    assert report(db, False, 0, root=7)["total"]["subtotal"]["input_tokens"] is None
    assert report(db, False, 0, root=5)["total"]["calls"] == 0
    assert "root_id" not in str(report(db, False, 0, shared=True))


if __name__ == "__main__":
    cluster = runpy.run_path(str(ROOT / "tests/P1-06/cluster.py"))["cluster"]
    with cluster() as dsn, psycopg.connect(dsn, autocommit=True) as db:
        migrate(db)
        exercise(db)

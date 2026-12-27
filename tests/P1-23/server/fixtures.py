"""PostgreSQL fixtures for waiting and unresolved writes in a disposable database."""

from uuid import uuid4


def seed(db, root_id, text="本次核对使用哪一批材料？", version=1):
    with db.transaction():
        row = db.execute(
            """SELECT t.scope_id,t.task_id,t.attempt_no,t.revision_no,m.principal_id
               FROM task t JOIN membership m USING(scope_id)
               WHERE t.root_id=%s FOR UPDATE OF t""",
            (root_id,),
        ).fetchone()
        s, task, attempt, revision, recipient = row
        db.execute(
            """UPDATE outbox SET consumed_at=clock_timestamp()
               WHERE scope_id=%s AND task_id=%s AND action='dispatch' AND consumed_at IS NULL""",
            (s, task),
        )
        db.execute(
            """UPDATE task SET state='waiting',holder=NULL,claimed_at=NULL,due=NULL
               WHERE scope_id=%s AND task_id=%s""",
            (s, task),
        )
        db.execute(
            "UPDATE root_task SET state='waiting' WHERE scope_id=%s AND root_id=%s",
            (s, root_id),
        )
        return str(
            db.execute(
                """INSERT INTO question(scope_id,root_id,revision_no,task_id,attempt_no,
               wait_version,recipient_id,text) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING question_id""",
                (s, root_id, revision, task, attempt, version, recipient, text),
            ).fetchone()[0]
        )


def pending(db, root_id, *, queryable=True, task_id=None):
    """Install a separately recorded uncertain write on an active, unbound task."""
    with db.transaction():
        s, task, attempt, state = db.execute(
            """SELECT scope_id,task_id,attempt_no,state FROM task WHERE root_id=%s
               AND (%s::bigint IS NULL OR task_id=%s) FOR UPDATE""",
            (root_id,task_id,task_id),
        ).fetchone()
        if state == "ready":
            db.execute(
                """UPDATE task SET state='running',holder='test',lease_epoch=lease_epoch+1,
                   lease_duration=interval '1 hour' WHERE scope_id=%s AND task_id=%s""",
                (s, task),
            )
        else:
            assert state == "running"
        connection = db.execute(
            """INSERT INTO resource(scope_id,kind,name) VALUES(%s,'connection',%s)
               RETURNING resource_id""",
            (s, uuid4().hex),
        ).fetchone()[0]
        db.execute(
            """INSERT INTO resource_version VALUES (%s,%s,1,sha256('example'),gen_random_uuid(),NULL)""",
            (s, connection),
        )
        ref = uuid4() if queryable else None
        oid = db.execute(
            """INSERT INTO intent(scope_id,task_id,business_key,request_hash,connection_id,connection_version,
                remote_identity_version,credential_version,query_ref)
               VALUES(%s,%s,gen_random_uuid(),sha256('write'),%s,1,gen_random_uuid(),gen_random_uuid(),%s)
               RETURNING operation_id""",
            (s, task, connection, ref),
        ).fetchone()[0]
        path = f"demo{oid}"
        db.execute(
            """INSERT INTO step(scope_id,task_id,attempt_no,call_path,step_no,input_hash)
               VALUES(%s,%s,%s,%s,1,sha256('example'))""",
            (s, task, attempt, path),
        )
        db.execute(
            """INSERT INTO operation(scope_id,task_id,business_key,operation_id,attempt_no,call_path,
                  step_no,connection_id,connection_version,remote_identity_version,credential_version,
                  queryable,query_ref)
               SELECT scope_id,task_id,business_key,operation_id,%s,%s,1,connection_id,connection_version,
                      remote_identity_version,credential_version,query_ref IS NOT NULL,query_ref
               FROM intent WHERE operation_id=%s""",
            (attempt, path, oid),
        )
        db.execute(
            "UPDATE operation SET observation='sending' WHERE operation_id=%s", (oid,)
        )
        db.execute(
            "UPDATE operation SET observation='unknown' WHERE operation_id=%s", (oid,)
        )
        return str(ref) if ref else None

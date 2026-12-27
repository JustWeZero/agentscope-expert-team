from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
from migrations import wait_blocked
from psycopg import errors

from app.storage import Lease, Scope, lock_lease, scoped

HASH = sha256(b"input").digest()
KEY = sha256(b"command").digest()
A = Scope(1, 1, 1, 1)
B = Scope(2, 1, 1, 2)
COMPRESSION_CONSTRAINT = "compression_request"
OTHER = Scope(3, 1, 2, 1)


def one(db, query, *args):
    return db.execute(query, args).fetchone()[0]


@contextmanager
def rejects(db, error, case, emit):
    try:
        with db.transaction():
            yield
    except error as exc:
        emit(
            case,
            expected=error.__name__,
            actual=type(exc).__name__,
            sqlstate=getattr(exc, "sqlstate", None),
            constraint=exc.diag.constraint_name
            if isinstance(exc, psycopg.Error)
            else None,
        )
    else:
        raise AssertionError(f"{case} accepted")


def catalog(db, emit, *, allowed_unvalidated=()):
    constraints = db.execute("""
        SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated
        FROM pg_constraint WHERE connamespace='public'::regnamespace ORDER BY 1,2
    """).fetchall()
    indexes = db.execute(
        "SELECT indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY indexname"
    ).fetchall()
    policies = db.execute(
        "SELECT tablename,qual FROM pg_policies WHERE schemaname='public' ORDER BY 1"
    ).fetchall()
    unvalidated = {(table, name) for table, name, _, valid in constraints if not valid}
    unexpected = unvalidated.difference(allowed_unvalidated)
    assert not unexpected, unexpected
    assert {"current_revision", "current_attempt", "receipt_pkey", "outbox_pkey"} <= {
        r[1] for r in constraints
    }
    assert {
        "receipt",
        "operation",
        "checkpoint",
        "task",
        "intent",
        "event",
        "membership",
    } <= {r[0] for r in policies}
    emit(
        "catalog",
        database=db.info.dbname,
        constraints=constraints,
        indexes=indexes,
        policies=policies,
    )


def seed(db):
    db.execute("""
        INSERT INTO organization DEFAULT VALUES;
        INSERT INTO principal(org_id,is_owner) VALUES (1,true),(1,false);
        INSERT INTO workspace(org_id,kind,personal_owner)
            VALUES (1,'public',NULL),(1,'shared',NULL),(1,'personal',1);
        INSERT INTO membership(org_id,workspace_id,principal_id)
            VALUES (1,1,1),(1,1,2),(1,2,1),(1,2,2);
        INSERT INTO resource(scope_id,kind,name) SELECT i,'agent','same' FROM generate_series(1,4) i;
        INSERT INTO resource(scope_id,kind,name) VALUES (1,'connection','original');
        INSERT INTO resource_version SELECT scope_id,resource_id,1,sha256('v1'),gen_random_uuid(),NULL FROM resource;
        INSERT INTO resource_version VALUES (1,1,2,sha256('v2'),gen_random_uuid(),NULL);
        GRANT SELECT ON membership,resource,resource_version,conversation,root_task,revision,receipt,
            task,attempt,step,checkpoint,current_checkpoint,object_ref,stored_object,event,outbox,
            intent,operation TO member_test;
        GRANT INSERT ON conversation TO member_test;
        GRANT UPDATE(scope_id) ON membership TO member_test;
    """)


def create_root(db, scope=1):
    conv = one(
        db,
        "INSERT INTO conversation(scope_id) VALUES (%s) RETURNING conversation_id",
        scope,
    )
    root = one(
        db,
        "INSERT INTO root_task(scope_id,conversation_id) VALUES (%s,%s) RETURNING root_id",
        scope,
        conv,
    )
    db.execute("INSERT INTO revision VALUES (%s,%s,1,%s)", (scope, root, HASH))
    return conv, root


def create_task(db, root, scope=1, resource=1, version=1):
    task = one(
        db,
        """INSERT INTO task(scope_id,root_id,revision_no,resource_id,version)
               VALUES (%s,%s,1,%s,%s) RETURNING task_id""",
        scope,
        root,
        resource,
        version,
    )
    db.execute(
        "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (%s,%s,1)",
        (scope, task),
    )
    return task


def dispatch(db, task, kind, version):
    event = one(
        db,
        """INSERT INTO event(scope_id,task_id,attempt_no,kind)
                VALUES (1,%s,1,%s) RETURNING event_id""",
        task,
        kind,
    )
    db.execute(
        "INSERT INTO outbox VALUES (1,%s,1,'dispatch',%s,%s)", (task, version, event)
    )
    return event


def receive(db, root, key=KEY):
    return one(
        db,
        """INSERT INTO receipt(scope_id,command,key_hash,input_hash,root_id)
        VALUES (1,'submit',%s,%s,%s) RETURNING receipt_id""",
        key,
        HASH,
        root,
    )


def identities(db, root, emit):
    for case, statement in [
        ("second_org", "INSERT INTO organization DEFAULT VALUES"),
        ("second_owner", "INSERT INTO principal(org_id,is_owner) VALUES (1,true)"),
        ("second_public", "INSERT INTO workspace(org_id,kind) VALUES (1,'public')"),
        (
            "duplicate_membership",
            "INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,1,1)",
        ),
    ]:
        with rejects(db, errors.UniqueViolation, "X01-" + case, emit):
            db.execute(statement)
    with rejects(db, errors.CheckViolation, "X03-personal", emit):
        db.execute(
            "INSERT INTO membership(org_id,workspace_id,principal_id) VALUES(1,3,2)"
        )
    with rejects(db, errors.ForeignKeyViolation, "X03-other-receipt", emit):
        db.execute(
            "INSERT INTO receipt VALUES (2,'submit',%s,%s,%s)", (KEY, HASH, root)
        )
    with rejects(db, errors.CheckViolation, "X03-other-root", emit):
        create_task(db, root, 2, 2)
    with rejects(db, errors.CheckViolation, "X03-other-version", emit):
        create_task(db, root, 1, 2)
    with rejects(db, errors.CheckViolation, "X03-wrong-kind", emit):
        create_task(db, root, 1, 5)
    with rejects(db, errors.CheckViolation, "X03-immutable-version", emit):
        db.execute(
            "UPDATE resource_version SET binding_ref=gen_random_uuid() WHERE scope_id=1"
        )
    db.execute(
        "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE version=2"
    )
    with rejects(db, errors.CheckViolation, "X03-revoked", emit):
        create_task(db, root, version=2)
    with rejects(db, errors.CheckViolation, "X03-revive", emit):
        db.execute("UPDATE resource_version SET revoked_at=NULL WHERE version=2")
    with rejects(db, errors.ForeignKeyViolation, "X09-missing-revision", emit):
        db.execute("UPDATE root_task SET revision_no=2 WHERE root_id=%s", (root,))
    with rejects(db, errors.CheckViolation, "X09-early-retry", emit):
        db.execute("UPDATE task SET attempt_no=2 WHERE root_id=%s", (root,))
    with rejects(db, errors.ForeignKeyViolation, "X09-missing-attempt", emit):
        db.execute("UPDATE task SET state='failed' WHERE root_id=%s", (root,))
        db.execute(
            "UPDATE task SET state='ready',attempt_no=2 WHERE root_id=%s", (root,)
        )
    db.execute("SET ROLE member_test")
    try:
        assert one(db, "SELECT count(*) FROM receipt") == 0
        for scope, expected in [(A, 1), (B, 0), (OTHER, 0)]:
            with scoped(db, scope):
                rows = db.execute("""SELECT (SELECT count(*) FROM receipt),(SELECT count(*) FROM task),
                    (SELECT count(*) FROM event),(SELECT count(*) FROM outbox),
                    (SELECT count(*) FROM root_task),(SELECT count(*) FROM conversation)""").fetchone()
                assert rows == (expected,) * 6
                emit(
                    "X03-rls",
                    role="member_test",
                    scope=scope,
                    counts=rows,
                    expected=expected,
                )
                with rejects(db, errors.InsufficientPrivilege, "X03-write-other", emit):
                    db.execute(
                        "INSERT INTO conversation(scope_id) VALUES (%s)",
                        (2 if expected else 1,),
                    )
                with rejects(
                    db, errors.InsufficientPrivilege, "G02-no-verification-access", emit
                ):
                    db.execute("SELECT * FROM verification")
                with rejects(
                    db, errors.InsufficientPrivilege, "G02-cannot-issue", emit
                ):
                    db.execute(
                        "INSERT INTO intent(scope_id,task_id,business_key) VALUES (1,1,gen_random_uuid())"
                    )
        assert one(db, "SELECT count(*) FROM receipt") == 0
        try:
            with scoped(db, replace(A, principal_id=2)):
                raise AssertionError("wrong principal")
        except PermissionError:
            emit("X03-mismatched-principal", rejected=True)
    finally:
        db.execute("RESET ROLE")


def transactions(db, dsn, emit):
    with rejects(db, errors.UniqueViolation, "X09-rollback", emit):
        _, root = create_root(db)
        task = create_task(db, root)
        receive(db, root)
        dispatch(db, task, "ready", "0")
        dispatch(db, task, "ready", "0")
    counts = db.execute("""SELECT (SELECT count(*) FROM root_task),(SELECT count(*) FROM task),
        (SELECT count(*) FROM receipt),(SELECT count(*) FROM event),(SELECT count(*) FROM outbox)""").fetchone()
    assert counts == (0,) * 5
    emit("X09-after-rollback", roots_tasks_receipts_events_outbox=counts)
    with psycopg.connect(dsn, autocommit=True) as peer, ThreadPoolExecutor(1) as pool:

        def rival():
            try:
                with peer.transaction():
                    _, other = create_root(peer)
                    dispatch(peer, create_task(peer, other), "ready", "0")
                    receive(peer, other)
            except errors.UniqueViolation as exc:
                assert exc.diag.constraint_name == "receipt_pkey"
                return one(
                    peer,
                    "SELECT receipt_id FROM receipt WHERE scope_id=1 AND command='submit' AND key_hash=%s",
                    KEY,
                )
            raise AssertionError("duplicate accepted")

        with db.transaction():
            conv, root = create_root(db)
            task = create_task(db, root)
            dispatch(db, task, "ready", "0")
            original = receive(db, root)
            assert one(peer, "SELECT count(*) FROM outbox") == 0
            contender = pool.submit(rival)
            wait_blocked(db, peer.info.backend_pid, db.info.backend_pid)
        assert original == contender.result(timeout=5)
    counts = db.execute("""SELECT (SELECT count(*) FROM root_task),(SELECT count(*) FROM receipt),
        (SELECT count(*) FROM event),(SELECT count(*) FROM outbox)""").fetchone()
    assert counts == (1,) * 4
    emit(
        "X09-race", contenders=2, receipt=original, roots_receipts_events_outbox=counts
    )
    with rejects(db, errors.UniqueViolation, "X09-content-conflict", emit):
        db.execute(
            "INSERT INTO receipt VALUES(1,'submit',%s,sha256('new'),%s)", (KEY, root)
        )
    assert one(db, "SELECT input_hash FROM receipt") == HASH
    return conv, root, task


def claim(db, task, seconds=30):
    row = db.execute(
        """UPDATE task SET state='running',holder='worker',lease_epoch=lease_epoch+1,
        lease_duration=make_interval(secs=>%s) WHERE scope_id=1 AND task_id=%s
        RETURNING scope_id,task_id,attempt_no,revision_no,stop_epoch,lease_epoch,holder""",
        (seconds, task),
    ).fetchone()
    return Lease(*row)


def renew(db, token):
    lock_lease(db, token)
    return db.execute(
        """UPDATE task SET due=clock_timestamp() WHERE scope_id=%s AND task_id=%s
        RETURNING claimed_at,due,lease_duration""",
        (token.scope_id, token.task_id),
    ).fetchone()


def leases(db, dsn, task, emit):
    old = claim(db, task, 0.6)
    with rejects(db, errors.CheckViolation, "X10-early-claim", emit):
        claim(db, task)
    with rejects(db, errors.CheckViolation, "X10-change-ttl", emit):
        db.execute("UPDATE task SET lease_duration=interval '1 hour'")
    samples = []
    for _ in range(5):
        with db.transaction():
            before = one(db, "SELECT clock_timestamp()")
            claimed, due, ttl = renew(db, old)
            after = one(db, "SELECT clock_timestamp()")
            assert ttl.total_seconds() == 0.6 and before + ttl <= due <= after + ttl
            samples.append((before, claimed, due, after))
    assert len({s[1] for s in samples}) == 1
    with psycopg.connect(dsn, autocommit=True) as peer, ThreadPoolExecutor(1) as pool:

        def blocked():
            with peer.transaction():
                renew(peer, old)

        with db.transaction():
            db.execute("SELECT FROM task WHERE task_id=%s FOR UPDATE", (task,))
            assert (
                peer.execute("SELECT * FROM task FOR UPDATE SKIP LOCKED").fetchone()
                is None
            )
            pending = pool.submit(blocked)
            wait_blocked(db, peer.info.backend_pid, db.info.backend_pid)
            blocked_at = one(db, "SELECT clock_timestamp()")
            assert blocked_at < due
            db.execute(
                "SELECT pg_sleep(greatest(0,extract(epoch FROM %s::timestamptz-clock_timestamp())))",
                (due,),
            )
        try:
            pending.result(timeout=5)
        except PermissionError:
            emit(
                "X10-locked-expiry",
                renewals=samples,
                blocked_at=blocked_at,
                due=due,
                refused_at=one(db, "SELECT clock_timestamp()"),
            )
        else:
            raise AssertionError("lock wait extended lease")
    token = claim(db, task)
    claimed = one(db, "SELECT claimed_at FROM task")
    assert claimed >= due and token == replace(old, lease_epoch=2)
    emit("X10-takeover", new=token, at=claimed, previous_due=due)
    for field, value in {
        "scope_id": 2,
        "task_id": 999,
        "attempt_no": 2,
        "revision_no": 2,
        "stop_epoch": 1,
        "lease_epoch": 1,
        "holder": "B",
    }.items():
        with rejects(db, PermissionError, "X10-token-" + field, emit):
            renew(db, replace(token, **{field: value}))
    for case, sql in [
        ("membership", "UPDATE membership SET enabled=false WHERE scope_id=1"),
        (
            "version",
            "UPDATE resource_version SET revoked_at=clock_timestamp() WHERE resource_id=1 AND version=1",
        ),
        ("stop", "UPDATE root_task SET stop_epoch=1"),
        ("cancel", "UPDATE root_task SET state='cancelled',stop_epoch=1"),
        (
            "revision",
            "INSERT INTO revision SELECT scope_id,root_id,2,input_hash FROM revision; UPDATE root_task SET revision_no=2",
        ),
        ("partial", "UPDATE root_task SET state='partial'"),
    ]:
        with rejects(db, PermissionError, "X10-" + case, emit):
            db.execute(sql)
            lock_lease(db, token)
    with db.transaction(force_rollback=True):
        db.execute("UPDATE root_task SET state='partial'")
        with rejects(db, errors.CheckViolation, "X28-terminal", emit):
            db.execute("UPDATE root_task SET state='active'")
    with db.transaction():
        renew(db, token)
    return token


def step(db, token, n, path="root"):
    db.execute(
        "INSERT INTO step VALUES(1,%s,%s,%s,%s,%s)",
        (token.task_id, token.attempt_no, path, n, HASH),
    )


def publish(db, token, n, key="data/file", path="root", manifest=None):
    lock_lease(db, token)
    args = (token.task_id, token.attempt_no, path, n)
    db.execute("INSERT INTO object_ref VALUES(1,%s,%s,%s,%s,'file',%s)", (*args, key))
    event = dispatch(db, token.task_id, "completed", f"{path}/{n}")
    db.execute(
        "INSERT INTO checkpoint VALUES(1,%s,%s,%s,%s,%s,%s,42,%s,1,'2.0.13',%s)",
        (*args, token.lease_epoch, manifest or f"manifest/{path}/{n}", HASH, event),
    )


def checkpoints(db, dsn, token, emit):
    task = token.task_id
    db.execute(
        "INSERT INTO stored_object VALUES (1,%s,'data/file',0,sha256(''))", (task,)
    )
    with rejects(db, errors.CheckViolation, "G06-negative-size", emit):
        db.execute(
            "INSERT INTO stored_object VALUES (1,%s,'data/bad',-1,%s)", (task, HASH)
        )
    with rejects(db, errors.CheckViolation, "G06-bad-hash", emit):
        db.execute(
            "INSERT INTO stored_object VALUES (1,%s,'data/bad',0,'short')", (task,)
        )
    with rejects(db, errors.UniqueViolation, "G06-key", emit):
        db.execute(
            "INSERT INTO stored_object VALUES (1,%s,'data/file',1,%s)", (task, HASH)
        )
    step(db, token, 1)
    with rejects(db, errors.CheckViolation, "G06-early-step", emit):
        step(db, token, 2)
    step(db, token, 1, "child")
    with rejects(db, errors.CheckViolation, "G06-skip", emit):
        publish(db, token, 2)
    with rejects(db, errors.ForeignKeyViolation, "G06-missing-object", emit):
        publish(db, token, 1, "data/missing")
    with rejects(db, errors.ForeignKeyViolation, "G06-cross-task", emit):
        _, other_root = create_root(db)
        other_task = create_task(db, other_root)
        db.execute(
            "INSERT INTO stored_object VALUES (1,%s,'data/other',0,sha256(''))",
            (other_task,),
        )
        publish(db, token, 1, "data/other")
    with rejects(db, PermissionError, "G06-stale", emit):
        publish(db, replace(token, lease_epoch=1), 1)
    with db.transaction():
        publish(db, token, 1)
    step(db, token, 2)
    with rejects(db, errors.CheckViolation, "G06-repeat", emit):
        publish(db, token, 1)
    with rejects(db, errors.UniqueViolation, "G06-manifest-key", emit):
        publish(db, token, 2, manifest="manifest/root/1")
    with rejects(db, errors.CheckViolation, "G06-immutable", emit):
        db.execute("UPDATE checkpoint SET bytes=43")
    with rejects(db, errors.ForeignKeyViolation, "G06-pinned", emit):
        db.execute("DELETE FROM stored_object")
    query = """SELECT (SELECT step_no FROM current_checkpoint WHERE call_path='root'),
             (SELECT count(*) FROM object_ref),(SELECT count(*) FROM event),(SELECT count(*) FROM outbox)"""
    with psycopg.connect(dsn, autocommit=True) as reader:
        with db.transaction(force_rollback=True):
            publish(db, token, 2)
            inside = db.execute(query).fetchone()
            outside = reader.execute(query).fetchone()
        rolled_back = reader.execute(query).fetchone()
    assert inside == (2, 2, 3, 3) and outside == rolled_back == (1, 1, 2, 2)
    with db.transaction():
        publish(db, token, 2)
        publish(db, token, 1, path="child")
    step(db, token, 3)
    heads = db.execute(
        "SELECT call_path,step_no FROM current_checkpoint ORDER BY 1"
    ).fetchall()
    assert heads == [("child", 1), ("root", 2)]
    assert db.execute(query).fetchone() == (2, 3, 4, 4)
    emit(
        "G06-publication",
        head_refs_events_outbox=[inside, outside, rolled_back],
        heads=heads,
        shared_object_refs=3,
    )
    db.execute("SET ROLE member_test")
    try:
        for scope, n in [(A, 2), (B, 0), (OTHER, 0)]:
            with scoped(db, scope):
                assert one(db, "SELECT count(*) FROM current_checkpoint") == n
                assert one(db, "SELECT count(*) FROM stored_object") == int(n > 0)
                emit("G06-scope", scope=scope, visible_heads=n)
    finally:
        db.execute("RESET ROLE")


IDENTITY = UUID(int=101)
CREDENTIAL = UUID(int=102)


def issue(db, task):
    key = uuid4()
    op = one(
        db,
        "INSERT INTO intent(scope_id,task_id,business_key) VALUES(1,%s,%s) RETURNING operation_id",
        task,
        key,
    )
    return key, op


def register(db, task, key, op, attempt=1, queryable=True, connection=5, step_no=1):
    db.execute(
        """INSERT INTO operation(scope_id,task_id,business_key,operation_id,attempt_no,
        call_path,step_no,connection_id,connection_version,remote_identity_version,
        credential_version,queryable,query_ref)
        VALUES(1,%s,%s,%s,%s,'root',%s,%s,1,%s,%s,%s,%s)""",
        (
            task,
            key,
            op,
            attempt,
            step_no,
            connection,
            IDENTITY,
            CREDENTIAL,
            queryable,
            uuid4() if queryable else None,
        ),
    )


def mark(db, token, op):
    with db.transaction():
        lock_lease(db, token)
        return db.execute(
            """UPDATE operation SET observation='sending'
            WHERE scope_id=%s AND task_id=%s AND operation_id=%s AND observation='prepared'
            AND tracking='active'""",
            (token.scope_id, token.task_id, op),
        ).rowcount


def operations(db, token, emit):
    task = token.task_id
    key, op = issue(db, task)
    db.execute(
        "UPDATE intent SET revoked_at=clock_timestamp() WHERE operation_id=%s", (op,)
    )
    with rejects(db, errors.CheckViolation, "G02-restore-intent", emit):
        db.execute("UPDATE intent SET revoked_at=NULL WHERE operation_id=%s", (op,))
    for ident in (op, op + 1000):
        with rejects(db, errors.ForeignKeyViolation, f"G02-revoked-{ident}", emit):
            register(db, task, key, ident)
    prepared = issue(db, task)
    register(db, task, *prepared, step_no=3)
    db.execute(
        "UPDATE intent SET revoked_at=clock_timestamp() WHERE operation_id=%s",
        (prepared[1],),
    )
    with rejects(db, errors.ForeignKeyViolation, "G02-revoked-prepared", emit):
        mark(db, token, prepared[1])
    original = issue(db, task)
    key, op = original
    with rejects(db, errors.UniqueViolation, "G02-duplicate-issuance", emit):
        db.execute(
            "INSERT INTO intent(scope_id,task_id,business_key) VALUES(1,%s,%s)",
            (task, key),
        )
    with rejects(db, errors.ForeignKeyViolation, "G02-wrong-number", emit):
        register(db, task, key, op + 1000)
    with rejects(db, errors.CheckViolation, "X44-agent-as-connection", emit):
        register(db, task, key, op, connection=1, step_no=3)
    with rejects(db, errors.CheckViolation, "G06-write-after-commit", emit):
        register(db, task, key, op, step_no=1)
    register(db, task, key, op, queryable=False, step_no=3)
    with rejects(db, errors.CheckViolation, "G02-detach", emit):
        db.execute("DELETE FROM operation WHERE operation_id=%s", (op,))
    for field in ("credential_version", "remote_identity_version"):
        with rejects(db, errors.CheckViolation, "X44-" + field, emit):
            db.execute(
                f"UPDATE operation SET {field}=gen_random_uuid() WHERE operation_id=%s",
                (op,),
            )
    with rejects(db, errors.CheckViolation, "X44-connection", emit):
        db.execute("UPDATE operation SET connection_id=1 WHERE operation_id=%s", (op,))
    with db.transaction(force_rollback=True):
        assert mark(db, token, op) == 1
    assert (
        one(db, "SELECT observation FROM operation WHERE operation_id=%s", op)
        == "prepared"
    )
    assert mark(db, token, op) == 1 and mark(db, token, op) == 0
    db.execute(
        "UPDATE operation SET observation='unknown',tracking='stopped' WHERE operation_id=%s",
        (op,),
    )
    with rejects(db, errors.CheckViolation, "G02-reset", emit):
        db.execute(
            "UPDATE operation SET observation='prepared' WHERE operation_id=%s", (op,)
        )
    with rejects(db, errors.CheckViolation, "G02-resend", emit):
        db.execute(
            "UPDATE operation SET observation='sending' WHERE operation_id=%s", (op,)
        )
    with db.transaction():
        db.execute(
            "UPDATE task SET state='failed',holder=NULL,claimed_at=NULL,due=NULL"
        )
        db.execute(
            "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES(1,%s,2)", (task,)
        )
        db.execute("UPDATE task SET state='ready',attempt_no=2")
        retry = claim(db, task)
        step(db, retry, 1)
    with rejects(db, PermissionError, "X10-old-attempt", emit):
        lock_lease(db, token)
    with rejects(db, errors.UniqueViolation, "G02-across-attempts", emit):
        register(db, task, key, op, 2)
    assert mark(db, retry, op) == 0
    finished = issue(db, task)
    register(db, task, *finished, 2)
    assert mark(db, retry, finished[1]) == 1
    db.execute(
        "UPDATE operation SET observation='succeeded',receipt_ref=gen_random_uuid() WHERE operation_id=%s",
        (finished[1],),
    )
    with rejects(db, errors.CheckViolation, "G02-overwrite-receipt", emit):
        db.execute(
            "UPDATE operation SET receipt_ref=gen_random_uuid() WHERE operation_id=%s",
            (finished[1],),
        )
    preview = one(
        db,
        "SELECT count(*) FROM operation WHERE observation IN ('sending','accepted','unknown')",
    )
    later = issue(db, task)
    register(db, task, *later, 2)
    assert mark(db, retry, later[1]) == 1
    db.execute(
        "UPDATE operation SET observation='accepted' WHERE operation_id=%s", (later[1],)
    )
    assert mark(db, retry, later[1]) == 0
    with rejects(db, errors.CheckViolation, "G02-accepted-reset", emit):
        db.execute(
            "UPDATE operation SET observation='prepared' WHERE operation_id=%s",
            (later[1],),
        )
    db.execute("UPDATE root_task SET state='partial'")
    state = db.execute(
        """SELECT r.state,o.tracking,o.observation,o.attempt_no,t.attempt_no
        FROM root_task r JOIN task t USING(scope_id,root_id) JOIN operation o USING(scope_id,task_id)
        WHERE operation_id=%s""",
        (op,),
    ).fetchone()
    assert state == ("partial", "stopped", "unknown", 1, 2) and preview == 1
    emit(
        "G02-local-stop",
        root_tracking_external_origin_current=state,
        preview_count=preview,
        original=op,
        additional=later[1],
        committed_sending_transitions_for_original=1,
    )
    return original, later, retry


def deletion(db, conv, original, later, retry, emit):
    sql = "DELETE FROM conversation WHERE scope_id=1 AND conversation_id=%s"
    with db.transaction(force_rollback=True):
        db.execute(sql, (conv,))
        assert one(db, "SELECT count(*) FROM verification") == 2
    assert (
        one(db, "SELECT count(*) FROM verification") == 0
        and one(db, "SELECT count(*) FROM operation") == 4
    )
    db.execute(sql, (conv,))
    tables = [
        "conversation",
        "root_task",
        "revision",
        "task",
        "attempt",
        "intent",
        "operation",
        "step",
        "checkpoint",
        "stored_object",
        "object_ref",
        "event",
        "outbox",
    ]
    remaining = {t: one(db, f"SELECT count(*) FROM {t}") for t in tables}
    assert not any(remaining.values())
    with rejects(db, PermissionError, "X09-deleted-token", emit):
        lock_lease(db, retry)
    assert db.execute(
        "SELECT receipt_id,root_id,input_hash FROM receipt"
    ).fetchall() == [(None, None, None)]
    db.execute("SET ROLE member_test")
    try:
        with scoped(db, A):
            assert one(db, "SELECT count(*) FROM receipt") == 0
            emit("X09-hidden-receipt", visible_rows=0)
    finally:
        db.execute("RESET ROLE")
    with db.transaction():
        _, new_root = create_root(db)
        replacement = claim(db, create_task(db, new_root))
        step(db, replacement, 1)
    with rejects(db, errors.UniqueViolation, "X09-replay-deleted", emit):
        receive(db, new_root)
    with rejects(db, errors.CheckViolation, "X09-rebind-deleted", emit):
        db.execute(
            "UPDATE receipt SET root_id=%s,input_hash=%s,receipt_id=gen_random_uuid()",
            (new_root, HASH),
        )
    with rejects(db, errors.ForeignKeyViolation, "G02-old-intent-deleted", emit):
        register(db, retry.task_id, *original)
    cur = db.execute("SELECT * FROM verification ORDER BY operation_id")
    fields = [f.name for f in cur.description]
    assert fields == [
        "operation_id",
        "scope_id",
        "connection_id",
        "connection_version",
        "remote_identity_version",
        "credential_version",
        "queryable",
        "query_ref",
        "observation",
        "marked_at",
        "observed_at",
    ]
    retained = cur.fetchall()
    assert [(row[0], row[6], row[8]) for row in retained] == [
        (original[1], False, "unknown"),
        (later[1], True, "accepted"),
    ]
    assert all(row[1:6] == (1, 5, 1, IDENTITY, CREDENTIAL) for row in retained)
    emit(
        "G02-delete",
        removed_counts=remaining,
        verification_columns=fields,
        retained=retained,
    )
    # A different live task and step rule out rejection merely due to a missing task.
    for phase in ("checking", "cleared"):
        for key, op in (original, later):
            for label, ident in (("same", op), ("new", 1000 + op)):
                with rejects(
                    db, errors.ForeignKeyViolation, f"G02-{phase}-{op}-{label}", emit
                ):
                    register(db, replacement.task_id, key, ident)
        if phase == "checking":
            clear = """DELETE FROM verification WHERE operation_id=%s AND scope_id=1
                AND connection_id=5 AND connection_version=1 AND remote_identity_version=%s
                AND credential_version=%s AND query_ref IS NOT DISTINCT FROM %s"""
            for row in retained:
                assert (
                    db.execute(clear, (row[0], uuid4(), CREDENTIAL, row[7])).rowcount
                    == 0
                )
                args = (row[0], IDENTITY, CREDENTIAL, row[7])
                assert db.execute(clear, args).rowcount == 1
                assert db.execute(clear, args).rowcount == 0
    assert one(db, "SELECT count(*) FROM verification") == 0
    assert one(db, "SELECT count(*) FROM operation") == 0
    assert (
        one(db, "SELECT count(*) FROM conversation WHERE conversation_id=%s", conv) == 0
    )
    assert one(db, "SELECT count(*) FROM outbox") == 0
    # Same registration path must still accept a freshly issued intent.
    fresh = issue(db, replacement.task_id)
    register(db, replacement.task_id, *fresh)
    emit(
        "G02-after-clear",
        verification_rows=0,
        old_conversations=0,
        outbox=0,
        rejected_replays=8,
        fresh_operation=one(db, "SELECT operation_id FROM operation"),
    )


def revoke_race(db, dsn, emit):
    with psycopg.connect(dsn, autocommit=True) as member, ThreadPoolExecutor(1) as pool:
        member.execute("SET ROLE member_test")
        with scoped(member, B):
            conv = one(
                member,
                "INSERT INTO conversation(scope_id) VALUES(2) RETURNING conversation_id",
            )
            pending = pool.submit(
                db.execute, "UPDATE membership SET enabled=false WHERE scope_id=2"
            )
            wait_blocked(member, db.info.backend_pid, member.info.backend_pid)
        assert pending.result(timeout=5).rowcount == 1
        try:
            with scoped(member, B):
                raise AssertionError("revoked membership allowed")
        except PermissionError:
            emit(
                "X03-revoke",
                revocation_waited=True,
                subsequent_access="denied",
                scope=B,
            )
        db.execute("DELETE FROM conversation WHERE conversation_id=%s", (conv,))
        db.execute("UPDATE membership SET enabled=true WHERE scope_id=2")


def reject_unlinked_compression(db, task, emit):
    for kind in ("context.compacting", "context.compacted"):
        try:
            db.execute(
                "INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES (1,%s,1,%s)",
                (task, kind),
            )
        except errors.CheckViolation as exc:
            assert exc.diag.constraint_name == COMPRESSION_CONSTRAINT
            emit(
                "compression_request_rejected",
                kind=kind,
                constraint=exc.diag.constraint_name,
                sqlstate=exc.sqlstate,
            )
        else:
            raise AssertionError(f"{kind} accepted without request_id")


def verify(db, dsn, emit, *, current=False):
    allowed = {("event", COMPRESSION_CONSTRAINT)} if current else set()
    catalog(db, emit, allowed_unvalidated=allowed)
    db.execute("CREATE ROLE member_test NOLOGIN")
    seed(db)
    conv, root, task = transactions(db, dsn, emit)
    if current:
        reject_unlinked_compression(db, task, emit)
    identities(db, root, emit)
    revoke_race(db, dsn, emit)
    consume = (
        "UPDATE outbox SET consumed_at=clock_timestamp() WHERE consumed_at IS NULL"
    )
    counts = [db.execute(consume).rowcount for _ in range(2)]
    assert counts == [1, 0]
    emit("X09-consume", affected_rows=counts)
    with rejects(db, errors.CheckViolation, "X09-reopen", emit):
        db.execute("UPDATE outbox SET consumed_at=NULL")
    token = leases(db, dsn, task, emit)
    checkpoints(db, dsn, token, emit)
    deletion(db, conv, *operations(db, token, emit), emit)

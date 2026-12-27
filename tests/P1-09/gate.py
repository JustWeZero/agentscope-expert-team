"""Exercise the scheduler's write gate through authenticated worker processes."""

from uuid import uuid4


def _snapshot(db, ticket):
    msg = ticket["offer"]["message"]
    return db.execute(
        """SELECT jsonb_build_object(
               'root', (SELECT to_jsonb(r) FROM root_task r
                        WHERE scope_id=1 AND root_id=rid),
               'task', (SELECT to_jsonb(t) FROM task t
                        WHERE scope_id=1 AND task_id=tid),
               'attempts', ARRAY(SELECT attempt_no FROM attempt
                                 WHERE scope_id=1 AND task_id=tid ORDER BY attempt_no),
               'events', ARRAY(SELECT to_jsonb(e) FROM event e
                               WHERE scope_id=1 AND task_id=tid ORDER BY event_id),
               'outbox', ARRAY(SELECT to_jsonb(o) FROM outbox o
                               WHERE scope_id=1 AND task_id=tid ORDER BY event_id,action),
               'enabled', (SELECT enabled FROM membership WHERE scope_id=1),
               'revoked_at', (SELECT revoked_at FROM resource_version
                              WHERE scope_id=1 AND resource_id=1 AND version=1),
               'live_lease', EXISTS (SELECT FROM task WHERE scope_id=1 AND task_id=tid
                                     AND due > clock_timestamp()))
           FROM (VALUES (%s::bigint,%s::bigint)) AS ids(rid,tid)""",
        (msg["root_id"], msg["task_id"]),
    ).fetchone()[0]


def _changed_tickets(ticket, other):
    yield "holder", dict(ticket, holder=other.holder)
    offer = ticket["offer"]
    epoch = str(int(offer["lease_epoch"]) + 1)
    yield "lease_epoch", dict(ticket, offer=dict(offer, lease_epoch=epoch))
    msg = offer["message"]
    changes = {
        key: str(int(msg[key]) + 1)
        for key in (
            "scope_id",
            "root_id",
            "task_id",
            "event_id",
            "resource_id",
            "stop_epoch",
        )
    }
    changes.update(
        {key: msg[key] + 1 for key in ("attempt_no", "revision_no", "version")}
    )
    changes["binding_ref"] = str(uuid4())
    for key, value in changes.items():
        changed = {**msg, key: value}
        changed["action_version"] = (
            f"v1:{changed['revision_no']}:{changed['stop_epoch']}"
        )
        yield key, dict(ticket, offer=dict(offer, message=changed))


def _delete_case(db, receipt):
    deleted = db.execute(
        "DELETE FROM conversation WHERE scope_id=1 AND conversation_id=%s",
        (receipt["conversation_id"],),
    )
    assert deleted.rowcount == 1


def _invalidate(db, case, receipt, ticket):
    root = (receipt["root_id"],)
    if case == "attempt":
        task = (ticket["offer"]["message"]["task_id"],)
        db.execute(
            """UPDATE task SET state='failed',holder=NULL,claimed_at=NULL,due=NULL
               WHERE scope_id=1 AND task_id=%s AND state='running'""",
            task,
        )
        db.execute(
            "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (1,%s,2)", task
        )
        changed = db.execute(
            """UPDATE task SET state='ready',attempt_no=2,ready_at=clock_timestamp()
               WHERE scope_id=1 AND task_id=%s AND state='failed'""",
            task,
        )
    elif case == "revision":
        db.execute(
            """INSERT INTO revision(scope_id,root_id,revision_no,input_hash,message)
               SELECT scope_id,root_id,2,input_hash,message FROM revision
               WHERE scope_id=1 AND root_id=%s AND revision_no=1""",
            root,
        )
        changed = db.execute(
            "UPDATE root_task SET revision_no=2 WHERE scope_id=1 AND root_id=%s", root
        )
    elif case == "stop":
        changed = db.execute(
            "UPDATE root_task SET stop_epoch=stop_epoch+1 WHERE scope_id=1 AND root_id=%s",
            root,
        )
    elif case == "member":
        changed = db.execute(
            "UPDATE membership SET enabled=false WHERE scope_id=1 AND enabled"
        )
    elif case == "deleted":
        return _delete_case(db, receipt)
    elif case == "version":
        changed = db.execute(
            """UPDATE resource_version SET revoked_at=clock_timestamp()
               WHERE scope_id=1 AND resource_id=1 AND version=1 AND revoked_at IS NULL"""
        )
    else:
        raise AssertionError(case)
    assert changed.rowcount == 1, case


def verify_gate(db, actor, other, submit, emit):
    def claim(case):
        assert actor.call("heartbeat")
        receipt = submit(f"gate-{case}")
        offer = actor.call("offer")
        assert offer and offer["message"]["root_id"] == receipt["root_id"]
        ticket = actor.call("claim", offer)
        assert ticket == {"offer": offer, "holder": actor.holder}
        return receipt, ticket

    def reject(case, ticket, *, changed=None, worker=actor, ops=("renew", "finish")):
        presented = changed or ticket
        before = _snapshot(db, ticket)
        if before["task"] and before["task"]["state"] == "running":
            assert before["live_lease"], case
        expected = {**dict.fromkeys(ops, False), "rows": before}
        observed = {op: worker.call(op, presented) for op in ops}
        observed["rows"] = _snapshot(db, ticket)
        emit(
            case,
            caller=worker.holder,
            ticket=presented,
            expected=expected,
            observed=observed,
        )
        assert observed == expected, case

    assert other.call("heartbeat") and other.holder != actor.holder
    receipt, ticket = claim("fields")
    reject("finish_before_start", ticket, ops=("finish",))
    assert actor.call("start", ticket)
    for field, changed in _changed_tickets(ticket, other):
        reject(f"changed_{field}", ticket, changed=changed)
    reject("different_session", ticket, worker=other)
    reject(
        "different_owner",
        ticket,
        changed=dict(ticket, holder=other.holder),
        worker=other,
    )

    assert actor.call("renew", ticket)
    assert actor.call("finish", ticket)
    rows = _snapshot(db, ticket)
    expected = {
        "root": "done",
        "task": "done",
        "holder": None,
        "due": None,
        "events": [
            "task.submitted",
            "task.transmitted",
            "task.claimed",
            "task.started",
            "task.done",
        ],
        "outbox": [["dispatch", True]],
    }
    observed = {
        "root": rows["root"]["state"],
        "task": rows["task"]["state"],
        "holder": rows["task"]["holder"],
        "due": rows["task"]["due"],
        "events": [e["kind"] for e in rows["events"]],
        "outbox": [[o["action"], o["consumed_at"] is not None] for o in rows["outbox"]],
    }
    emit("finish_once", expected=expected, observed=observed, rows=rows)
    assert observed == expected
    reject("closed_ticket", ticket, ops=("start", "renew", "finish"))
    _delete_case(db, receipt)

    # The release is irrevocable. Keep this last in the isolated database.
    for case in ("attempt", "revision", "stop", "member", "deleted", "version"):
        receipt, ticket = claim(case)
        assert actor.call("start", ticket)
        with db.transaction():
            _invalidate(db, case, receipt, ticket)
        try:
            reject(f"invalidated_{case}", ticket)
        finally:
            if case == "member":
                db.execute("UPDATE membership SET enabled=true WHERE scope_id=1")
            if case != "deleted":
                _delete_case(db, receipt)

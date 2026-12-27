import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from statistics import median
from threading import Barrier

import httpx
from checks import counts

LEASE = 2.4


def eventually(read, timeout=6):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := read():
            return result
        time.sleep(0.01)
    raise AssertionError("condition not reached")


def protocol(db, owner, body, url, key, emit):
    hello = {"v": 1, "isolation": "probe", "capability": "direct"}
    with httpx.Client(base_url=url, trust_env=False) as client:
        assert (
            client.post(
                "/hello", json=hello, headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )
        for change in (
            {"v": 2},
            {"v": True},
            {"v": 1.0},
            {"capability": "inference"},
            {"isolation": "unknown"},
            {"holder": "other"},
            {},
        ):
            request = {**hello, **change} if change else {}
            result = client.post(
                "/hello", json=request, headers={"Authorization": "Bearer " + key}
            )
            emit("protocol", body=request, expected=422, status=result.status_code)
            assert result.status_code == 422
    assert db.execute("SELECT count(*) FROM executor").fetchone() == (0,)
    owner.call("X10-09a", "tasks", body, "closed", 409, "admission_closed")
    db.execute("INSERT INTO queue_policy VALUES(1,1,true,8,1,'probe')")
    owner.call("X10-09a", "tasks", body, "none", 503, "executor_unavailable")
    assert not any(counts(db).values())


def ledger(db, root):
    return db.execute(
        """
        SELECT jsonb_build_object('task',to_jsonb(t),'root',to_jsonb(r),
               'events', (SELECT jsonb_agg(e ORDER BY event_id) FROM event e
                          WHERE e.scope_id=t.scope_id AND e.task_id=t.task_id),
               'actions',(SELECT jsonb_agg(o ORDER BY event_id) FROM outbox o
                          WHERE o.scope_id=t.scope_id AND o.task_id=t.task_id))
        FROM task t JOIN root_task r USING(scope_id,root_id) WHERE root_id=%s""",
        (root,),
    ).fetchone()[0]


def compete(db, a, b, submit, emit):
    receipt = submit("race")
    with ThreadPoolExecutor(2) as pool:
        offers = list(pool.map(lambda x: x.call("offer"), (a, b)))
        assert offers[0] and offers[0] == offers[1]
        gate = Barrier(2, timeout=4)

        def take(actor):
            gate.wait()
            return actor.call("claim", offers[0])

        claims = list(pool.map(take, (a, b)))
    assert claims.count(None) == 1
    winner = (a, b)[int(claims[0] is None)]
    ticket = claims[0] or claims[1]
    assert ticket["holder"] == winner.holder and winner.call("start", ticket)
    assert not winner.call("start", ticket) and winner.call("finish", ticket)
    rows = ledger(db, receipt["root_id"])
    emit("compete", offers=offers, claims=claims, expected_claims=1, rows=rows)
    assert len(rows["events"]) == 5 and rows["actions"][0]["consumed_at"]
    assert rows["root"]["state"] == "done"


def beat(*actors):
    for actor in actors:
        assert actor.call("heartbeat") is True


def start(actor):
    offer = actor.call("offer")
    assert offer
    ticket = actor.call("claim", offer)
    assert ticket and actor.call("start", ticket)
    return ticket


def cancel(client, receipt, key):
    path = "tasks/" + receipt["root_id"]
    snap = client.call("cancel", path)
    return client.call("cancel", path + "/cancel", snap["allowed_actions"][0], key)


def drained(db):
    eventually(
        lambda: db.execute(
            "SELECT NOT EXISTS(SELECT FROM outbox WHERE consumed_at IS NULL)"
        ).fetchone()[0]
    )


def delivery(db, a, b, submit, emit):
    beat(a, b)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(a.call, "offer", True)
        listener = eventually(
            lambda: (
                db.execute(
                    """SELECT pid FROM pg_stat_activity WHERE application_name='aet-scheduler'
               AND query='LISTEN aet_queue'"""
                ).fetchone()
                or db.execute(
                    """SELECT pid FROM pg_stat_activity WHERE application_name='aet-scheduler'
               AND query LIKE '%scheduler_candidates%' AND query LIKE '%dispatch%' AND state='idle'"""
                ).fetchone()
            )
        )
        receipt = submit("notify")
        first = pending.result()
    assert first and first["message"]["root_id"] == receipt["root_id"]
    assert b.call("offer") == first
    ticket = b.call("claim", first)
    assert ticket and not a.call("claim", first)
    assert b.call("start", ticket) and b.call("finish", ticket)
    emit(
        "offer_redelivery",
        listener=listener,
        dropped=first,
        claimed=ticket,
        rows=ledger(db, receipt["root_id"]),
    )

    # Both workers are between calls. No LISTEN connection exists when NOTIFY commits.
    assert not db.execute("""SELECT 1 FROM pg_stat_activity WHERE application_name='aet-scheduler'
                         AND query LIKE '%scheduler_candidates%' AND query LIKE '%dispatch%'""").fetchone()
    one, two = submit("missed-1"), submit("missed-2")
    with db.transaction():
        db.execute("SELECT 1 FROM task WHERE root_id=%s FOR UPDATE", (one["root_id"],))
        late = b.call("offer")
        assert late["message"]["root_id"] == two["root_id"]
    early = a.call("offer")
    assert early["message"]["root_id"] == one["root_id"]
    # Both offers predate either claim. Only one slot is available across the workspace.
    with ThreadPoolExecutor(2) as pool:
        results = list(
            pool.map(
                lambda pair: pair[0].call("claim", pair[1]), [(a, early), (b, late)]
            )
        )
    assert results.count(None) == 1
    i = int(results[0] is None)
    worker, loser = (a, b) if i == 0 else (b, a)
    assert worker.call("start", results[i])
    assert loser.call("offer") is None
    running = db.execute("SELECT count(*) FROM active_leases").fetchone()[0]
    assert running == 1 and worker.call("finish", results[i])
    recovered = start(loser)
    assert recovered["offer"] == (early, late)[1 - i] and loser.call(
        "finish", recovered
    )
    emit(
        "lost_notify_skip_locked",
        listeners=0,
        held_root=one["root_id"],
        skipped_to=late,
        offers=[early, late],
        claims=results,
        run_limit=1,
        running=running,
        recovered=recovered,
        rows=[ledger(db, x["root_id"]) for x in (one, two)],
    )


def lease_row(db, root):
    return db.execute(
        """SELECT claimed_at,due,lease_epoch,attempt_no,clock_timestamp()
                         FROM task WHERE root_id=%s""",
        (root,),
    ).fetchone()


def takeover(db, a, b, submit, emit, n):
    beat(a, b)
    root = submit(f"abandon-{n}")["root_id"]
    old = start(a)
    initial = lease_row(db, root)
    samples = []
    for _ in range(n):
        time.sleep(LEASE / 4)
        beat(a)
        before = db.execute("SELECT clock_timestamp()").fetchone()[0]
        assert a.call("renew", old)
        claimed, due, epoch, attempt, after = lease_row(db, root)
        assert (
            before + timedelta(seconds=LEASE) <= due <= after + timedelta(seconds=LEASE)
        )
        assert (claimed, epoch, attempt) == (initial[0], 1, 1)
        samples.append([before, due, after])
    claimed, due, epoch, attempt, now = lease_row(db, root)
    if n:
        assert initial[1] < now < due
    assert b.call("offer") is None
    beat(b)
    polls = []

    def scan():
        offered = b.call("offer", True)
        polls.append(
            [db.execute("SELECT clock_timestamp()").fetchone()[0], bool(offered)]
        )
        return offered

    offered = eventually(scan)
    assert (
        offered["lease_epoch"] == "2" and offered["message"] == old["offer"]["message"]
    )
    assert not a.call("renew", old) and not a.call("finish", old)
    assert b.call("claim", old["offer"]) is None
    fresh = b.call("claim", offered)
    assert fresh and b.call("start", fresh)
    new = lease_row(db, root)
    assert new[0] >= due and new[2:4] == (2, 1)
    before = ledger(db, root)
    rejected = {op: a.call(op, old) for op in ("start", "renew", "finish")}
    assert not any(rejected.values()) and ledger(db, root) == before
    assert b.call("finish", fresh) and not b.call("finish", fresh)
    rows = ledger(db, root)
    assert [e["lease_epoch"] for e in rows["events"] if e["kind"] == "task.done"] == [2]
    assert len(rows["actions"]) == 1 and rows["actions"][0]["consumed_at"]
    emit(
        "takeover",
        renewals=n,
        first=initial,
        old=old,
        samples=samples,
        stopped_heartbeat_at=now,
        last_due=due,
        polls=polls,
        ticket=fresh,
        lease=new,
        scan_delay_ms=(new[0] - due).total_seconds() * 1000,
        stale_results=rejected,
        old_writes=0,
        rows=rows,
    )


def waiting(db, blocker):
    def waiter():
        db.execute("SELECT pg_stat_clear_snapshot()")
        return db.execute(
            """SELECT pid, usename, pg_blocking_pids(pid), locktype
               FROM pg_locks JOIN pg_stat_activity USING(pid)
               WHERE NOT granted AND %s=ANY(pg_blocking_pids(pid))""",
            (blocker,),
        ).fetchone()

    return eventually(waiter)


def race_pair(db, a, b, owner, submit, emit, first, second):
    beat(a, b)
    key = first + "-" + second
    root = submit(key)["root_id"]
    ticket = start(a)
    path = "tasks/" + root
    action = owner.call("race", path)["allowed_actions"][0]

    def invoke(op):
        if op == "cancel":
            expected = (409, "stale_action") if first == "finish" else (200, None)
            return owner.call("race", path + "/cancel", action, key, *expected)
        return a.call(op, ticket)

    with ThreadPoolExecutor(2) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM task WHERE root_id=%s FOR UPDATE", (root,))
            x = pool.submit(invoke, first)
            head = waiting(db, db.info.backend_pid)
            y = pool.submit(invoke, second)
            tail = waiting(db, head[0])
            assert head[1] == ("aet_tasks" if first == "cancel" else "aet_scheduler")
            assert tail[1] == ("aet_tasks" if second == "cancel" else "aet_scheduler")
        results = [x.result(), y.result()]
    assert results[0] and (results[1] is False if first == "cancel" else results[1])
    drained(db)
    rows = ledger(db, root)
    state = "done" if first == "finish" else "cancelled"
    assert rows["task"]["state"] == rows["root"]["state"] == state
    assert rows["root"]["stop_epoch"] == int(state == "cancelled")
    assert [e["kind"] for e in rows["events"]][-1:] == ["task." + state] and len(
        rows["events"]
    ) == 5
    assert len(rows["actions"]) == 1 + int(state == "cancelled")
    assert not a.call("finish", ticket) and not a.call("renew", ticket)
    emit(
        "race",
        first=first,
        second=second,
        waiting=[head, tail],
        responses=results,
        expected=state,
        rows=rows,
    )


def races(db, a, b, owner, submit, emit):
    for first, second in [
        ("finish", "cancel"),
        ("cancel", "finish"),
        ("cancel", "renew"),
        ("renew", "cancel"),
    ]:
        race_pair(db, a, b, owner, submit, emit, first, second)

    beat(a, b)
    root = submit("wait-expiry")["root_id"]
    old = start(a)
    with ThreadPoolExecutor(1) as pool:
        with db.transaction():
            db.execute("SELECT 1 FROM task WHERE root_id=%s FOR UPDATE", (root,))
            pending = pool.submit(a.call, "finish", old)
            blocked = waiting(db, db.info.backend_pid)
            _, due, _, _, before = lease_row(db, root)
            assert before < due
            eventually(lambda: lease_row(db, root)[-1] >= due)
        assert pending.result() is False
    after = lease_row(db, root)
    assert after[-1] >= due and after[2] == 1
    fresh = start(b)
    assert fresh["offer"]["lease_epoch"] == "2" and b.call("finish", fresh)
    emit(
        "expired_while_blocked",
        waiting=blocked,
        before=before,
        due=due,
        after=after,
        stale=False,
        rows=ledger(db, root),
    )


def auto(db, a, b, owner, submit, emit):
    beat(a, b)
    root = submit("auto")["root_id"]
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(a.call, "run", LEASE + 0.6)

        def started():
            return db.execute(
                """SELECT t.claimed_at,t.due FROM task t JOIN event e USING(scope_id,task_id)
                 WHERE t.root_id=%s AND e.kind='task.started'""",
                (root,),
            ).fetchone()

        claimed, due = eventually(started)
        renewal = eventually(
            lambda: db.execute(
                """SELECT due,clock_timestamp() FROM task WHERE root_id=%s AND due>%s""",
                (root, due),
            ).fetchone()
        )
        open_tx = db.execute("""SELECT pid FROM pg_stat_activity WHERE application_name='aet-scheduler'
                             AND state LIKE 'idle in transaction%'""").fetchall()
        assert not open_tx and not run.done()
        result = run.result()
        assert result["completed"] and result["stopped"] - result["started"] >= LEASE
        emit(
            "auto_renew",
            claimed_at=claimed,
            initial_due=due,
            renewal=renewal,
            open_idle_transactions=open_tx,
            worker=result,
            rows=ledger(db, root),
        )
        receipt = submit("cooperative")
        root = receipt["root_id"]
        pending = pool.submit(a.call, "run", 8)
        eventually(started)
        cancel(owner, receipt, "cooperative")
        result = pending.result()
        assert not result["completed"] and result["cancelled"]
        drained(db)
        emit("stop_callback", worker=result, rows=ledger(db, root))


def measure(db, a, b, submit, emit):
    samples = {"listen": [], "missed": []}
    for i in range(5):
        for mode, series in samples.items():
            beat(a, b)
            actor = (a, b)[i % 2]
            with ThreadPoolExecutor(1) as pool:
                if mode == "listen":
                    pending = pool.submit(actor.call, "offer", True)
                    listener = eventually(
                        lambda: db.execute(
                            """SELECT pid FROM pg_stat_activity WHERE application_name='aet-scheduler'
                            AND (query='LISTEN aet_queue' OR (query LIKE '%scheduler_candidates%'
                            AND query LIKE '%dispatch%'))"""
                        ).fetchone()
                    )
                else:
                    listener = None
                begin = time.perf_counter_ns()
                receipt = submit(f"perf-{mode}-{i}")
                root = receipt["root_id"]
                oldest, age = (
                    db.execute("""SELECT task_id, extract(epoch FROM clock_timestamp()-ready_at)*1000
                                        FROM task WHERE state='ready' ORDER BY ready_at,task_id LIMIT 1""").fetchone()
                )
                offer = pending.result() if listener else actor.call("offer")
                received = time.perf_counter_ns()
            assert (
                offer
                and offer["message"]["root_id"] == root
                and int(offer["message"]["task_id"]) == oldest
            )
            ticket = actor.call("claim", offer)
            confirmed = time.perf_counter_ns()
            assert ticket and actor.call("start", ticket)
            started = time.perf_counter_ns()
            ready, sent, claim, start_ts, claim_event = db.execute(
                """SELECT t.ready_at,max(e.occurred_at) FILTER(WHERE kind='task.transmitted'),
                      t.claimed_at,max(e.occurred_at) FILTER(WHERE kind='task.started'),
                      max(e.occurred_at) FILTER(WHERE kind='task.claimed')
                   FROM task t JOIN event e USING(scope_id,task_id,attempt_no)
                   WHERE root_id=%s AND e.lease_epoch=t.lease_epoch
                   GROUP BY t.ready_at,t.claimed_at""",
                (root,),
            ).fetchone()
            assert ready <= sent <= claim <= claim_event <= start_ts and age >= 0
            assert actor.call("finish", ticket)
            rows = ledger(db, root)
            assert len(rows["events"]) == 5 and rows["task"]["state"] == "done"
            sample = {
                "oldest_ready_ms": float(age),
                "queue_to_send_ms": (sent - ready).total_seconds() * 1000,
                "send_to_claim_ms": (claim - sent).total_seconds() * 1000,
                "schedule_ms": (claim - ready).total_seconds() * 1000,
                "claim_to_start_ms": (start_ts - claim).total_seconds() * 1000,
                "client_to_start_ack_ms": (started - begin) / 1e6,
            }
            emit(
                "timing",
                mode=mode,
                iteration=i,
                worker_pid=actor.pid,
                holder=actor.holder,
                listener=listener,
                client_ns=[begin, received, confirmed, started],
                queue_head=oldest,
                claimed_at=claim,
                ms=sample,
                rows=rows,
            )
            series.append(sample)
    for mode, items in samples.items():
        stats = {}
        for field in items[0]:
            data = [s[field] for s in items]
            stats[field] = [round(v, 3) for v in (min(data), median(data), max(data))]
        emit("summary", mode=mode, n=len(items), min_median_max=stats, errors=0)


def access(client, receipt, body, key):
    assert client.call("replay", "tasks", body, key) == receipt
    client.call(
        "conflict",
        "tasks",
        dict(body, message="different"),
        key,
        409,
        "idempotency_conflict",
    )
    assert client.call("read", "task-receipts?command=submit", key=key) == receipt
    assert client.call("read", "task-receipts/" + receipt["receipt_id"]) == receipt
    assert client.call("read", "tasks/" + receipt["root_id"])["allowed_actions"]
    assert client.call("read", "tasks/" + receipt["root_id"] + "/events")["events"]


def capacity(db, a, b, owner, member, body, submit, emit):
    beat(a, b)
    db.execute("UPDATE queue_policy SET enabled=false")
    owner.call("closed", "tasks", body, "workspace-switch", 409, "admission_closed")
    db.execute("UPDATE queue_policy SET enabled=true, isolation='other'")
    owner.call("isolation", "tasks", body, "wrong-pool", 503, "executor_unavailable")
    db.execute("UPDATE queue_policy SET isolation='probe',queue_limit=1")
    member_body = dict(body, resource_id="2")
    disabled = member.call("before-revoke", "tasks", member_body, "wait-owner")
    db.execute("UPDATE membership SET enabled=false WHERE scope_id=2")
    assert a.call("offer") is None
    first = submit("shared")
    db.execute("UPDATE membership SET enabled=true WHERE scope_id=2")
    cancel(member, disabled, "inactive")
    eventually(
        lambda: (
            db.execute("""SELECT count(*)=1 AND bool_and(action='dispatch' AND scope_id=1)
                                      FROM outbox WHERE consumed_at IS NULL""").fetchone()[
                0
            ]
        )
    )
    emit(
        "inactive_queue",
        inactive=disabled,
        accepted=first,
        rows=ledger(db, disabled["root_id"]),
    )
    member.call("cross-member", "tasks", member_body, "other", 429, "queue_full")
    before = counts(db)
    for i in range(5):
        beat(a, b)
        barrier = Barrier(6, timeout=5)

        def reject(j, barrier=barrier, i=i):
            barrier.wait()
            client, data = (owner, body) if j % 2 else (member, member_body)
            return client.call(
                "full", "tasks", data, f"full-{i}-{j}", 429, "queue_full"
            )["error"]["code"]

        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(reject, range(6)))
        after = counts(db)
        assert before == after
        emit(
            "full",
            iteration=i,
            limit=1,
            results=results,
            before=before,
            after=after,
            enqueued=after["task"] - before["task"],
        )
    access(owner, first, body, "shared")
    assert counts(db) == before
    cancel(owner, first, "shared")
    drained(db)
    beat(a, b)
    # Start with one free place. Distinct keys and users must share it.
    before = counts(db)
    barrier = Barrier(2, timeout=4)

    def race(args):
        client, data, key = args
        barrier.wait()
        response = client.client.post(
            "tasks", json=data, headers={"Idempotency-Key": key}
        )
        rid = response.headers["x-request-id"]
        emit(
            "last_slot_request",
            actor=client.role,
            body=data,
            key=key,
            result=response.json(),
            request_id=rid,
            status=response.status_code,
            server_ns=client.timings.pop(rid),
        )
        return response.status_code, response.json()

    inputs = [(owner, body, "last-owner"), (member, member_body, "last-member")]
    with ThreadPoolExecutor(2) as pool:
        got = list(pool.map(race, inputs))
    assert sorted(s for s, _ in got) == [200, 429]
    winner = next(i for i, (status, _) in enumerate(got) if status == 200)
    assert got[1 - winner][1]["error"]["code"] == "queue_full"
    after = counts(db)
    assert all(after[k] - before[k] == 1 for k in before)
    emit("last_slot", responses=got, before=before, after=after)
    db.execute("UPDATE queue_policy SET enabled=false")
    assert a.call("run", 0)["completed"]
    assert ledger(db, got[winner][1]["root_id"])["root"]["state"] == "done"
    db.execute("UPDATE queue_policy SET enabled=true,queue_limit=8")


def outage(db, a, b, owner, body, submit, emit):
    beat(a, b)
    active = submit("outage-active")
    ticket = start(a)
    queued = submit("outage-ready")
    registrations = db.execute(
        "SELECT holder,expires_at FROM executor ORDER BY holder"
    ).fetchall()
    assert {str(r[0]) for r in registrations} == {a.holder, b.holder}
    a.kill()
    b.kill()
    observed = eventually(
        lambda: db.execute(
            """SELECT clock_timestamp() WHERE NOT EXISTS(
           SELECT 1 FROM executor WHERE expires_at>clock_timestamp())"""
        ).fetchone(),
        timeout=25,
    )
    assert all(expiry <= observed[0] for _, expiry in registrations)
    before = counts(db)
    owner.call("outage", "tasks", body, "refused", 503, "executor_unavailable")
    access(owner, queued, body, "outage-ready")
    access(owner, active, body, "outage-active")
    after = counts(db)
    assert before == after
    rows = [ledger(db, r["root_id"]) for r in (active, queued)]
    assert [r["task"]["state"] for r in rows] == ["running", "ready"]
    assert [r["task"]["lease_epoch"] for r in rows] == [1, 0]
    for receipt in (active, queued):
        cancel(owner, receipt, "dead-" + receipt["root_id"])
    drained(db)
    final = [ledger(db, r["root_id"]) for r in (active, queued)]
    assert all(r["root"]["state"] == r["task"]["state"] == "cancelled" for r in final)
    emit(
        "all_offline",
        killed=[a.pid, b.pid],
        registered=registrations,
        offline_at=observed[0],
        active=ticket,
        before=before,
        after=after,
        pending=rows,
        cancelled=final,
    )


def reduced_quota(db, a, b, submit, emit):
    beat(a, b)
    db.execute("UPDATE queue_policy SET run_limit=2")
    root = submit("lower-quota-a")["root_id"]
    original = start(a)
    due = lease_row(db, root)[1]
    submit("lower-quota-b")
    other = start(b)
    db.execute("UPDATE queue_policy SET run_limit=1")
    while True:
        assert b.call("renew", other)
        if db.execute("SELECT clock_timestamp()>=%s", (due,)).fetchone()[0]:
            break
        time.sleep(0.2)
    offer = a.call("offer")
    claim = a.call("claim", offer) if offer else None
    running = db.execute(
        "SELECT count(*) FROM task WHERE due>clock_timestamp()"
    ).fetchone()[0]
    emit(
        "quota_reduced",
        limit=1,
        active=other,
        expired=original,
        offer=offer,
        claim=claim,
        live_leases=running,
        expected=1,
    )
    assert not claim and running == 1
    assert b.call("finish", other)
    fresh = start(a)
    assert (
        fresh["offer"]["lease_epoch"] == "2"
        and fresh["offer"]["message"] == original["offer"]["message"]
    )
    assert not a.call("finish", original) and a.call("finish", fresh)
    emit("same_holder", old=original, new=fresh, rows=ledger(db, root))


def health_loss(db, a, b, submit, emit):
    beat(a, b)
    root = submit("lost-heartbeats")["root_id"]
    old = start(a)
    claimed, due, *_ = lease_row(db, root)
    expiry = db.execute(
        "SELECT expires_at FROM executor WHERE holder=%s", (a.holder,)
    ).fetchone()[0]

    def pause(bound):
        while True:
            beat(b)
            now = db.execute("SELECT clock_timestamp()").fetchone()[0]
            if now >= bound:
                return now
            time.sleep(0.2)

    disconnected = pause(expiry)
    assert (
        not a.call("heartbeat")
        and not a.call("renew", old)
        and not a.call("finish", old)
    )
    assert b.call("offer") is None
    before = lease_row(db, root)
    assert before[0] == claimed and before[1] == due and before[-1] < due
    pause(due)
    ticket = start(b)
    assert ticket["offer"]["lease_epoch"] == "2"
    assert b.call("finish", ticket)
    emit(
        "health_expired_before_lease",
        old=old,
        expires_at=expiry,
        disconnected=disconnected,
        still_leased=before,
        new=ticket,
        rows=ledger(db, root),
    )


def late_start(db, a, b, submit, emit):
    beat(a, b)
    root = submit("blocked-start")["root_id"]
    old = a.call("claim", a.call("offer"))
    with ThreadPoolExecutor(1) as pool:
        with db.transaction():
            db.execute("LOCK TABLE event IN SHARE MODE")
            pending = pool.submit(a.call, "start", old)
            blocker = waiting(db, db.info.backend_pid)
            _, due, _, _, before = lease_row(db, root)
            assert before < due
            eventually(lambda: lease_row(db, root)[-1] >= due)
        started = pending.result()
    rows = ledger(db, root)
    emit(
        "start_blocked_on_event",
        before=before,
        due=due,
        after=lease_row(db, root)[-1],
        waiting=blocker,
        expected=False,
        observed=started,
        rows=rows,
    )
    assert not started and rows["events"][-1]["kind"] == "task.claimed"
    fresh = start(b)
    assert fresh["offer"]["lease_epoch"] == "2" and b.call("finish", fresh)


def run_live(db, a, b, owner, member, body, submit, emit):
    late_start(db, a, b, submit, emit)
    reduced_quota(db, a, b, submit, emit)
    compete(db, a, b, submit, emit)
    delivery(db, a, b, submit, emit)
    for n in (0, 5):
        takeover(db, a, b, submit, emit, n)
    races(db, a, b, owner, submit, emit)
    auto(db, a, b, owner, submit, emit)
    measure(db, a, b, submit, emit)
    capacity(db, a, b, owner, member, body, submit, emit)
    outage(db, a, b, owner, body, submit, emit)

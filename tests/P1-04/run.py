import json
import os
import platform
import statistics
import time
from datetime import timedelta

import psycopg
from actors import Actor
from cluster import cluster
from protocol import DDL, act, enqueue


def log(case, **details):
    print(
        json.dumps(dict(case=case, **details), default=str, ensure_ascii=False),
        flush=True,
    )


def eq(value, expected):
    if value != expected:
        raise AssertionError((value, expected))


def sql(q, *args):
    return db.execute(q, args).fetchall()


def scalar(q, *args):
    return sql(q, *args)[0][0]


def seed(*ids):
    with db.transaction():
        for i in ids:
            enqueue(db, i)


def snapshot(i):
    return {
        "row": sql(
            "select state,attempt,rev,stop,allowed,holder,epoch,due,claimed from task where id=%s",
            i,
        ),
        "events": sql(
            "select kind,epoch,holder,rev,at_ts from event where id=%s order by seq", i
        ),
        "outbox": sql(
            "select topic,sent,epoch from outbox where id=%s order by topic", i
        ),
        "parent": scalar("select wakes from parent where child=%s", i),
    }


def check(i, state, events, wakes):
    s = snapshot(i)
    eq(s["row"][0][0], state)
    eq([e[0] for e in s["events"]], events.split())
    eq(s["parent"], wakes)
    eq(
        s["outbox"],
        [("dispatch", True, 0)] + ([("wake", True, s["row"][0][6])] if wakes else []),
    )
    return s


def wait_block(*who):
    end = time.monotonic() + 3
    while time.monotonic() < end:
        blockers = {p.name: scalar("select pg_blocking_pids(%s)", p.dbpid) for p in who}
        if all(blockers.values()):
            return blockers
        time.sleep(0.003)
    raise AssertionError(("not blocked", blockers))


def atomic():
    with db.transaction(force_rollback=True):
        enqueue(db, 1)
        eq(snapshot(1)["outbox"], [("dispatch", False, 0)])
        eq(len(snapshot(1)["events"]), 1)
        eq(a("claim", 1, 1), None)
    empty = sql(
        "select (select count(*) from task),(select count(*) from event),(select count(*) from outbox),(select count(*) from parent)"
    )[0]
    eq(empty, (0, 0, 0, 0))
    seed(1, 2)
    a("begin")
    first = a("claim", 1, 1)
    skipped = b("claim", 1, 2)
    eq((first["key"][0], skipped["key"][0]), (1, 2))
    a("rollback")
    eq(snapshot(1)["outbox"], [("dispatch", False, 0)])
    picked = b("scan", 1, 1, 1)
    key = picked["rows"][0]["key"]
    expected = check(1, "running", "ready claim", 0)
    b("begin")
    eq(b("act", key, "done"), 1)
    eq(snapshot(1), expected)
    b("rollback")
    eq(snapshot(1), expected)
    eq(b("act", key, "done"), 1)
    eq(b("deliver", 1), 1)
    eq(b("deliver", 1), 0)
    log(
        "rollback_skip",
        empty=empty,
        locked_id=1,
        other_id=skipped["key"][0],
        rescanned=picked,
        after_abort=expected,
        after_retry=check(1, "done", "ready claim done", 1),
    )


def takeover():
    seed(3)
    a("begin")
    old = a("claim", 3, 3, 0.45)
    eq(b("claim", 3, 3), None)
    eq(a("pause"), "paused")
    idle = sql("select state,xact_start from pg_stat_activity where pid=%s", a.dbpid)
    eq(idle, [("idle", None)])
    new = b("scan", 3, 3, 1)
    live = new["rows"][0]
    eq(new["polls"] > 1 and live["at"] >= old["expiry"], True)
    eq(live["key"], (3, 1, 1, 0, 2, "B"))
    eq(old["key"], (3, 1, 1, 0, 1, "A"))
    current = check(3, "running", "ready claim claim", 0)
    a.resume()
    stale = {k: a("act", old["key"], k) for k in ["renew", "done", "wake"]}
    eq(list(stale.values()), [0, 0, 0])
    eq(snapshot(3), current)
    eq(b("act", live["key"], "done"), 1)
    eq(a("act", old["key"], "wake"), 0)
    eq(b("act", live["key"], "done"), 0)
    eq(snapshot(3)["outbox"], [("dispatch", True, 0), ("wake", False, 2)])
    before = snapshot(3)
    with db.transaction(force_rollback=True):
        eq(
            sql("delete from outbox where id=3 and topic='wake' returning epoch"),
            [(2,)],
        )
        stale_wake = act(db, old["key"], "wake")
        good_wake = act(db, live["key"], "wake")
        eq((stale_wake, good_wake), (0, 1))
    eq(snapshot(3), before)
    b("begin")
    interrupted = b("sweep")
    eq(interrupted[:2], (3, 1))
    eq(snapshot(3), before)
    b("rollback")
    eq(snapshot(3), before)
    replay = b("sweep")
    eq(replay[:2], (3, 1))
    eq(b("sweep"), None)
    eq(a("deliver", 3), 0)
    final = check(3, "done", "ready claim claim done", 1)
    eq([x[2] for x in final["events"]], [None, "A", "B", "B"])
    log(
        "takeover",
        old=old,
        idle=idle,
        scan=new,
        stale=stale,
        after_takeover=current,
        final=final,
        no_conflict_wake=[stale_wake, good_wake],
        rollback_sweep=interrupted,
        committed_sweep=replay,
    )


def renew_once(worker, key, ttl):
    before = scalar("select clock_timestamp()")
    eq(worker("act", key, "renew"), 1)
    due, after = sql("select due,clock_timestamp() from task where id=%s", key[0])[0]
    if not before + ttl <= due <= after + ttl:
        raise AssertionError(
            f"renewal outside one TTL: expected {ms(ttl)} ms, "
            f"observed {ms(due - after)} to {ms(due - before)} ms"
        )
    return {"before": before, "due": due, "after": after}


def renewal_takeover():
    seed(4)
    ttl = timedelta(milliseconds=1200)
    old = a("claim", 4, 4, ttl.total_seconds())
    renewals = []
    for _ in range(5):
        time.sleep(0.3)
        renewals.append(renew_once(a, old["key"], ttl))

    last = renewals[-1]
    eq(old["expiry"] < last["after"] < last["due"], True)
    eq(a("pause_idle"), "paused")
    try:
        eq(b("claim", 4, 4), None)
        scan = b("scan", 4, 4, 1)
    finally:
        a.resume()
    live = scan["rows"][0]
    eq(live["eligible"], last["due"])
    eq(live["at"] >= last["due"], True)
    eq(live["key"], (4, 1, 1, 0, 2, "B"))
    current = snapshot(4)
    stale = {op: a("act", old["key"], op) for op in ("renew", "done", "wake")}
    eq(stale, {"renew": 0, "done": 0, "wake": 0})
    eq(snapshot(4), current)
    renewed = renew_once(b, live["key"], timedelta(seconds=30))
    eq(b("act", live["key"], "done"), 1)
    eq(b("act", live["key"], "done"), 0)
    eq(b("deliver", 4), 1)
    eq(b("deliver", 4), 0)
    final = check(4, "done", "ready claim " + "renew " * 5 + "claim renew done", 1)
    log(
        "renewal_takeover",
        old=old,
        ttl_ms=ms(ttl),
        renewals=renewals,
        scan=scan,
        stale=stale,
        new_renewal=renewed,
        final=final,
    )


def orders():
    cases = [
        ("done", "cancel", 0, "done", "done", 1),
        ("cancel", "done", 0, "cancelled", "cancel", 0),
        ("renew", "cancel", 1, "cancelled", "renew cancel", 0),
        ("cancel", "renew", 0, "cancelled", "cancel", 0),
        ("revise", "done", 0, "superseded", "revise", 0),
        ("done", "revise", 0, "done", "done", 1),
        ("renew", "revise", 1, "superseded", "renew revise", 0),
        ("revise", "renew", 0, "superseded", "revise", 0),
        ("renew", "done", 1, "done", "renew done", 1),
        ("done", "renew", 0, "done", "done", 1),
        ("revoke", "done", 0, "running", "revoke", 0),
        ("cancel", "revise", 0, "cancelled", "cancel", 0),
        ("revise", "cancel", 0, "superseded", "revise", 0),
    ]
    for i, (fst, snd, n, state, ev, wakes) in enumerate(cases, 10):
        seed(i)
        token = a("claim", i, i)["key"]
        a("begin")
        eq(a("act", token, fst), 1)
        b.send("act", token, snd)
        blocked = wait_block(b)
        eq(blocked["B"], [a.dbpid])
        a("commit")
        changes = b.read()
        eq(changes, n)
        eq(a("act", token, "done"), 0)
        eq(a("act", token, "renew"), 0)
        eq(a("act", token, "wake"), 0)
        eq(b("deliver", i), wakes)
        eq(b("deliver", i), 0)
        s = check(i, state, "ready claim " + ev, wakes)
        eq(
            s["row"][0][2:5],
            (
                1 + int(state == "superseded"),
                int(state == "cancelled"),
                fst != "revoke",
            ),
        )
        log(
            "order",
            i=i,
            first=fst,
            second=snd,
            blocked_by=blocked,
            second_rows=changes,
            final=s,
        )


def controls():
    seed(30, 31, 32)
    old = a("claim", 30, 30, 0.15)
    key = old["key"]
    db.execute(
        "select pg_sleep(greatest(0,extract(epoch from %s::timestamptz-clock_timestamp()))+.01)",
        (old["expiry"],),
    )
    eq([a("act", key, op) for op in ("renew", "done", "wake")], [0] * 3)
    new = a("claim", 30, 30)
    eq(new["key"], (30, 1, 1, 0, 2, "A"))
    a("begin")
    weak = a("act", key, "done", "no_epoch")
    a("rollback")
    strong = a("act", key, "done")
    eq((weak, strong), ((1, 0), 0))
    check(30, "running", "ready claim claim", 0)
    eq(a("act", new["key"], "done"), 1)
    eq(a("deliver", 30), 1)
    log(
        "same_holder",
        no_epoch_update_wake_rolled_back=weak,
        guarded=strong,
        final=check(30, "done", "ready claim claim done", 1),
    )
    active = a("claim", 31, 31, 0.50)
    key = active["key"]
    with db.transaction():
        sql("select id from task where id=31 for update")
        a("begin")
        a.send("act", key, "done", "start_time")
        b.send("act", key, "done")
        blockers = wait_block(a, b)
        started = scalar("select clock_timestamp()")
        eq(started < active["expiry"], True)
        db.execute(
            "select pg_sleep(greatest(0,extract(epoch from %s::timestamptz-clock_timestamp()))+.02)",
            (active["expiry"],),
        )
        released = scalar("select clock_timestamp()")
    weak = a.read()
    a("rollback")
    strong = b.read()
    eq((weak, strong), (1, 0))
    log(
        "lock_expiry",
        waiting_at=started,
        expiry=active["expiry"],
        release_after=released,
        blocked_by=blockers,
        now_rolled_back=weak,
        guarded=strong,
        final=check(31, "running", "ready claim", 0),
    )
    key = a("claim", 32, 32)["key"]
    rejects = []
    for j in range(6):
        wrong = list(key)
        wrong[j] = "B" if j == 5 else wrong[j] + 10
        rejects.append([a("act", tuple(wrong), op) for op in ("renew", "done", "wake")])
    eq(rejects, [[0, 0, 0]] * 6)
    eq(a("act", key, "done"), 1)
    eq(a("deliver", 32), 1)
    log("token", affected=rejects, final=check(32, "done", "ready claim done", 1))


def ms(dt):
    return round(dt.total_seconds() * 1000, 3)


def perf():
    per_run = []
    for r in range(7):
        lo = 100 + r * 10
        ids = list(range(lo, lo + 8))
        hi = ids[-1]
        seed(*ids)
        initial = a("batch", lo, hi)
        due = initial[0]["expiry"]
        eq([x["expiry"] for x in initial], [due] * 8)
        eq(a("pause_idle"), "paused")
        result = b("scan", lo, hi, 8)
        eq(result["polls"] > 8, True)
        a.resume()
        rows = result["rows"]
        eq([x["key"][0] for x in rows], ids)
        for x, y in zip(initial, rows):
            eq(y["eligible"], due)
            eq(y["key"][1:], (1, 1, 0, 2, "B"))
            eq(a("act", x["key"], "done"), 0)
            eq(b("act", y["key"], "done"), 1)
            eq(b("act", y["key"], "done"), 0)
            eq(b("deliver", y["key"][0]), 1)
        outcome = sql(
            """select t.id,t.attempt,t.claimed,
            (select count(*) from event e where e.id=t.id and e.attempt=t.attempt and e.kind='done'),
            (select count(*) from event e where e.id=t.id and e.attempt=t.attempt and e.kind='claim'),
            (select count(*) from outbox o where o.id=t.id and o.topic='wake' and sent),
            p.wakes,t.state,t.holder,t.epoch
            from task t join parent p on p.child=t.id where id between %s and %s order by id""",
            lo,
            hi,
        )
        eq(
            outcome,
            [(x["key"][0], 1, x["at"], 1, 2, 1, 1, "done", "B", 2) for x in rows],
        )
        claim_ms = [ms(x[2] - due) for x in outcome]
        commit_ms = [ms(x["confirmed"] - due) for x in rows]
        eq(all(0 <= x <= y for x, y in zip(claim_ms, commit_ms)), True)
        per_run.append((claim_ms, commit_ms))
        log(
            "batch",
            run=r + 1,
            due=due,
            empty_polls=result["polls"] - 8,
            claim_ms=claim_ms,
            confirmed_ms=commit_ms,
            db=outcome,
            rows=rows,
        )

    def stats(vals):
        return [min(vals), round(statistics.median(vals), 4), max(vals)]

    for k, label in enumerate(["claim", "confirmed"]):
        values = [pair[k] for pair in per_run]
        log(
            "timing",
            metric=label,
            first=stats([v[0] for v in values]),
            last=stats([v[-1] for v in values]),
            per_batch=[statistics.median(v) for v in values],
            all=stats([value for batch in values for value in batch]),
        )


def main():
    global db, a, b
    with (
        cluster() as cfg,
        psycopg.connect(**cfg, autocommit=True, application_name="observer") as db,
    ):
        db.execute(DDL)
        a = Actor(cfg, "A")
        b = Actor(cfg, "B")
        try:
            eq(len({a.pid, b.pid, os.getpid()}), 3)
            eq(len({a.dbpid, b.dbpid, db.info.backend_pid}), 3)
            log(
                "setup",
                host=platform.platform(),
                python=platform.python_version(),
                psycopg=psycopg.__version__,
                processes=[(p.name, p.pid, p.dbpid) for p in [a, b]]
                + [("observer", os.getpid(), db.info.backend_pid)],
                environment=sql("""select clock_timestamp(),current_setting('server_version'),
                    current_setting('transaction_isolation'),current_setting('fsync'),current_setting('synchronous_commit')"""),
            )
            atomic()
            takeover()
            renewal_takeover()
            orders()
            controls()
            perf()
            completed = {1, 3, 4, 10, 15, 18, 19, 30, 32} | {
                100 + r * 10 + k for r in range(7) for k in range(8)
            }
            all_ids = completed | {2, 11, 12, 13, 14, 16, 17, 20, 21, 22, 31}
            ledger = sql("""select t.id,t.attempt,t.state='done',
                    (select count(*) from event e where e.id=t.id and e.attempt=t.attempt and e.kind='done'),
                    (select count(*) from outbox o where o.id=t.id and o.attempt=t.attempt and o.topic='wake'),
                    (select count(*) from outbox o where o.id=t.id and o.attempt=t.attempt and o.topic='wake' and sent),
                    p.wakes from task t join parent p on p.child=t.id order by t.id""")
            eq(
                ledger,
                [
                    (i, 1, i in completed, *([int(i in completed)] * 4))
                    for i in sorted(all_ids)
                ],
            )
            log(
                "summary",
                attempts=len(ledger),
                max_per_attempt=max(row[3] for row in ledger),
                commits=sum(row[3] for row in ledger),
                wakes=sum(row[6] for row in ledger),
                ledger=ledger,
            )
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    main()
    log("PASS", shutdown=True)

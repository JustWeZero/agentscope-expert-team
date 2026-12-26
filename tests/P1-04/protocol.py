from time import monotonic, sleep

DDL = """
CREATE TABLE task (
 id int PRIMARY KEY, attempt int NOT NULL DEFAULT 1, rev int NOT NULL DEFAULT 1,
 stop int NOT NULL DEFAULT 0, allowed bool NOT NULL DEFAULT true,
 state text NOT NULL DEFAULT 'ready', holder text, epoch int NOT NULL DEFAULT 0,
 due timestamptz NOT NULL DEFAULT clock_timestamp(), claimed timestamptz, lease_duration interval
);
CREATE TABLE parent (child int PRIMARY KEY REFERENCES task, wakes int NOT NULL DEFAULT 0);
CREATE TABLE event (
 seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 id int REFERENCES task, attempt int, rev int, epoch int, holder text, kind text,
 at_ts timestamptz DEFAULT clock_timestamp()
);
CREATE TABLE outbox (
 id int REFERENCES task, attempt int, rev int, epoch int, topic text, sent bool DEFAULT false,
 PRIMARY KEY(id,attempt,topic)
);
"""


def event(c, i, k):
    return c.execute(
        """insert into event(id,attempt,rev,epoch,holder,kind)
        select id,attempt,rev,epoch,holder,%s from task where id=%s""",
        (k, i),
    ).rowcount


def enqueue(c, i):
    c.execute("insert into task(id) values (%s)", (i,))
    c.execute("insert into parent(child) values (%s)", (i,))
    event(c, i, "ready")
    c.execute(
        "insert into outbox(id,attempt,rev,epoch,topic) values (%s,1,1,0,'dispatch')",
        (i,),
    )


def claim(c, holder, lo, hi, ttl=30, deadline=None):
    pick = c.execute(
        """select t.id,t.due from task t
        where id between %s and %s and allowed and due <= statement_timestamp()
          and (state='running' or (state='ready' and exists
             (select 1 from outbox b where b.id=t.id and b.attempt=t.attempt
                and b.rev=t.rev and b.topic='dispatch' and not b.sent)))
        order by due,id for update of t skip locked limit 1""",
        (lo, hi),
    ).fetchone()
    if not pick:
        return None
    i, eligible = pick
    row = c.execute(
        """update task set state='running',holder=%s,epoch=epoch+1,
        claimed=clock_timestamp(),lease_duration=lease.duration,
        due=coalesce(%s::timestamptz,clock_timestamp()+lease.duration)
        from (select %s*interval '1 second' as duration) lease
        where id=%s returning id,attempt,rev,stop,epoch,holder,due,claimed""",
        (holder, deadline, ttl, i),
    ).fetchone()
    event(c, i, "claim")
    c.execute(
        """update outbox set sent=true where id=%s and attempt=%s and topic='dispatch' and not sent""",
        row[:2],
    )
    return {"key": row[:6], "eligible": eligible, "expiry": row[6], "at": row[7]}


def scan(c, holder, lo, hi, count, cadence=0.020):
    end = monotonic() + 5
    rows = []
    polls = 0
    while len(rows) < count:
        if monotonic() >= end:
            raise TimeoutError((lo, hi, len(rows)))
        polls += 1
        with c.transaction():
            row = claim(c, holder, lo, hi)
        if row is None:
            sleep(cadence)
        else:
            row["confirmed"] = c.execute("select clock_timestamp()").fetchone()[0]
            rows.append(row)
    return {"rows": rows, "polls": polls}


def wake(c, key):
    return c.execute(
        """insert into outbox(id,attempt,rev,epoch,topic)
        select t.id,t.attempt,t.rev,t.epoch,'wake' from task t
        where (t.id,t.attempt,t.rev,t.stop,t.epoch,t.holder)=(%s,%s,%s,%s,%s,%s)
        and t.state='done' and exists (
            select 1 from event e where e.id=t.id and e.attempt=t.attempt and e.rev=t.rev
              and e.epoch=t.epoch and e.holder=t.holder and e.kind='done')
        on conflict do nothing""",
        key,
    ).rowcount


def deliver(c, i):
    return c.execute(
        """with sent as (
         update outbox set sent=true where id=%s and topic='wake' and not sent returning id
        ) update parent p set wakes=wakes+1 from sent where p.child=sent.id""",
        (i,),
    ).rowcount


def sweep(c):
    row = c.execute("""select id from outbox where topic='wake' and not sent
        order by id for update skip locked limit 1""").fetchone()
    if not row:
        return None
    return (
        row[0],
        deliver(c, row[0]),
        c.execute("select clock_timestamp()").fetchone()[0],
    )


def act(c, key, op, guard="full"):
    i = key[0]
    c.execute("select id from task where id=%s for update", (i,)).fetchone()
    if op == "wake":
        return wake(c, key)
    if op == "cancel":
        sql = "state='cancelled',stop=stop+1"
    elif op == "revise":
        sql = "state='superseded',rev=rev+1"
    elif op == "revoke":
        sql = "allowed=false"
    elif op == "renew":
        sql = "due=clock_timestamp()+lease_duration"
    elif op == "done":
        sql = "state='done'"
    else:
        raise ValueError(op)
    if op in ("cancel", "revise", "revoke"):
        pred = "id=%s and attempt=%s and rev=%s and state in ('ready','running')"
        args = key[:3]
    else:
        clock = "now()" if guard == "start_time" else "clock_timestamp()"
        epoch = "true" if guard == "no_epoch" else "epoch=%s"
        pred = f"""id=%s and attempt=%s and rev=%s and stop=%s and {epoch} and holder=%s
                 and state='running' and allowed and due>{clock}"""
        args = key[:4] + key[5:] if guard == "no_epoch" else key
    n = c.execute(f"update task set {sql} where {pred}", args).rowcount
    if n:
        event(c, i, op)
        if op == "done" and guard == "no_epoch":
            return n, wake(c, key)
        if op == "done" and wake(c, key) != 1:
            raise RuntimeError("missing wake intent")
    return n


def batch(c, holder, lo, hi):
    deadline = c.execute("select clock_timestamp()+interval '300 ms'").fetchone()[0]
    return [claim(c, holder, i, i, deadline=deadline) for i in range(lo, hi + 1)]

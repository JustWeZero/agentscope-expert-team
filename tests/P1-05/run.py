import json
import os
import platform
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "P1-04"))

import operation
import protocol
from cluster import cluster
from peer import service
from worker import EXITS, worker


def log(case, **values):
    print(
        json.dumps({"case": case, **values}, default=str, ensure_ascii=False),
        flush=True,
    )


def eq(actual, expected):
    if actual != expected:
        raise AssertionError(f"got {actual!r}, expected {expected!r}")


@dataclass(frozen=True)
class Case:
    name: str
    mode: str
    fault: str
    cut: str | None
    at_loss: str
    recovery: str
    final: str
    statuses: tuple


CASES = [
    Case("normal", "lookup", "normal", None, "done", "denied", "done", (201,)),
    Case(
        "proven_unsent",
        "blind",
        "normal",
        "before_send",
        "prepared",
        "POST",
        "done",
        (201,),
    ),
    Case(
        "gate_gap",
        "lookup",
        "normal",
        "after_gate",
        "sending",
        "GET",
        "unknown",
        (404, 404),
    ),
    Case("gate_gap", "blind", "normal", "after_gate", "sending", "hold", "unknown", ()),
    Case(
        "saved_receipt",
        "blind",
        "normal",
        "before_commit",
        "received",
        "reuse",
        "done",
        (201,),
    ),
    Case(
        "saved_receipt",
        "lookup",
        "normal",
        "before_commit",
        "received",
        "reuse",
        "done",
        (201,),
    ),
    Case("accepted", "lookup", "accepted", None, "accepted", "GET", "done", (202, 200)),
    Case("accepted", "blind", "accepted", None, "accepted", "hold", "accepted", (202,)),
    Case(
        "wrong_echo",
        "lookup",
        "wrong",
        None,
        "unknown",
        "GET",
        "unknown",
        ("disconnect", 200, 200),
    ),
    Case("late", "lookup", "late", None, "sending", "GET", "done", (201, 200)),
    Case("late", "blind", "late", None, "sending", "hold", "done", (201,)),
    Case("deleted", "blind", "late", None, "sending", "hold", "cleared", (201,)),
    Case("revoked", "lookup", "normal", None, "prepared", "denied", "prepared", ()),
]
for cycle in range(5):
    pair = [
        Case(
            "lost",
            "lookup",
            "drop",
            "disconnected",
            "sending",
            "GET",
            "done",
            ("disconnect", 200),
        ),
        Case(
            "lost",
            "blind",
            "drop",
            "disconnected",
            "sending",
            "hold",
            "unknown",
            ("disconnect",),
        ),
    ]
    CASES.extend(pair if cycle % 2 == 0 else reversed(pair))
CASES.append(
    Case(
        "deleted_lookup",
        "lookup",
        "drop",
        "disconnected",
        "sending",
        "denied",
        "cleared",
        ("disconnect", 200),
    )
)


def snapshot(db, i):
    rows = db.execute(
        """SELECT state,holder,epoch,attempt,allowed,wakes FROM task JOIN parent ON child=id WHERE id=%s""",
        (i,),
    ).fetchone()
    op = db.execute(
        """SELECT phase,receipt_id FROM operation WHERE task_id=%s""", (i,)
    ).fetchone()
    events = db.execute(
        "SELECT kind,holder,epoch FROM event WHERE id=%s ORDER BY seq", (i,)
    ).fetchall()
    wakes = db.execute(
        "SELECT sent FROM outbox WHERE id=%s AND topic='wake'", (i,)
    ).fetchall()
    return {"task": rows, "op": op, "events": events, "wake_sent": wakes}


def reject_replacement(db, i, write, deleted=False, original=False):
    candidate = write if original else replace(write, op_id=f"replacement-{i}")
    try:
        operation.prepare(db, 1000 + i, candidate)
    except psycopg.IntegrityError as exc:
        constraint = "live_write" if deleted else "operation_business_id_key"
        eq(exc.diag.constraint_name, constraint)
    else:
        raise AssertionError(
            f"{write.business_id} re-registered after deletion={deleted}"
        )
    eq(
        db.execute("SELECT count(*) FROM task WHERE id=%s", (1000 + i,)).fetchone(),
        (0,),
    )
    return "rejected"


def trial(cfg, db, peer, i, case):
    op_id, business_id = db.execute(
        "INSERT INTO live_intent(business_id) VALUES (%s) RETURNING op_id,business_id",
        (f"transfer-{i}",),
    ).fetchone()
    eq(op_id, f"op-{i}")
    write = operation.Write(
        op_id, case.mode, "scope-1/connection-1/identity-v1", business_id, 7
    )
    operation.prepare(db, i, write)
    trace = {}
    delayed = case.fault == "late"
    peer.release.clear()
    peer.posted.clear()
    with worker(cfg, peer.port, i, "A") as a:
        trace["A"] = a.lease
        if case.name == "revoked":
            with db.transaction():
                eq(protocol.act(db, a.lease["key"], "revoke"), 1)
        if delayed:
            a.pipe.send(None)
            eq(peer.posted.wait(5), True)
        else:
            trace["first"] = a.step(case.cut)
        before = snapshot(db, i)
        trace["at_loss"] = before
        ledger = peer.audit()
        trace["posts_at_loss"] = sum(
            r["op_id"] == write.op_id and r["method"] == "POST"
            for r in ledger["requests"]
        )
        trace["entries_at_loss"] = sum(
            p["business_id"] == write.business_id for p in ledger["postings"]
        )
        sent = int(case.name not in ("gate_gap", "proven_unsent", "revoked"))
        eq((trace["posts_at_loss"], trace["entries_at_loss"]), (sent, sent))
        eq(before["op"][0], case.at_loss)
        eq(before["task"][0], "done" if case.at_loss == "done" else "running")
        if case.cut:
            eq(trace["first"]["exit"], EXITS[case.cut])
        if case.cut in ("before_send", "after_gate"):
            eq(trace["first"]["inside"], ("running", "sending"))
        if case.name == "saved_receipt":
            eq(trace["first"]["inside"], ("done", "done"))
            eq(before["wake_sent"], [])
            eq([e[0] for e in before["events"]], ["ready", "claim"])
        if case.name in ("normal", "revoked"):
            trace["recovery"] = a.step()
        else:
            with worker(cfg, peer.port, i, "B") as b:
                trace["B"] = b.lease
                eq(b.lease["key"], (i, 1, 1, 0, 2, "B"))
                eq(b.lease["at"] >= a.lease["expiry"], True)
                eq(b.lease["pid"] != a.lease["pid"], True)
                if case.name == "deleted_lookup":
                    delete_and_check(cfg, db, peer, i, write, trace)
                trace["recovery"] = b.step()
                if delayed:
                    late_reply(cfg, db, peer, a, b, case, i, write, trace)
                trace["replay"] = b.step()
                expected = (
                    "denied" if case.final in ("done", "cleared") else case.recovery
                )
                eq(trace["replay"]["action"], expected)
        eq(trace["recovery"]["action"], case.recovery)

    if case.name == "lost" and case.mode == "blind":
        trace["replacement"] = reject_replacement(db, i, write)

    with db.transaction():
        eq(protocol.deliver(db, i), int(case.final == "done"))
        eq(protocol.deliver(db, i), 0)
    final = snapshot(db, i)
    trace["final"] = final
    if case.final == "cleared":
        trace["after_clear"] = reject_replacement(db, i, write, deleted=True)
        trace["reuse_deleted_id"] = reject_replacement(
            db, i, write, deleted=True, original=True
        )
        eq(
            operation.check_deleted(db, peer.port, write.op_id, f"{i}-again"),
            {"action": "absent"},
        )
        eq(final, {"task": None, "op": None, "events": [], "wake_sent": []})
        eq(
            db.execute(
                "SELECT count(*) FROM operation WHERE op_id=%s", (write.op_id,)
            ).fetchone(),
            (0,),
        )
    else:
        complete = case.final == "done"
        eq(final["op"][0], case.final)
        eq(final["task"][0], "done" if complete else "running")
        eq(final["task"][-1], int(complete))
        eq(final["wake_sent"], [(True,)] if complete else [])
        done = [e for e in final["events"] if e[0] == "done"]
        eq(done, [("done", *final["task"][1:3])] if complete else [])
    return write, trace


def delete_and_check(cfg, db, peer, i, write, trace):
    operation.forget(db, i)
    eq(snapshot(db, i), {"task": None, "op": None, "events": [], "wake_sent": []})
    eq(
        db.execute(
            "SELECT * FROM live_intent WHERE business_id=%s", (write.business_id,)
        ).fetchone(),
        None,
    )
    retained = db.execute(
        """SELECT task_id,business_id,units,receipt_id,phase,mode,binding
        FROM operation WHERE op_id=%s""",
        (write.op_id,),
    ).fetchone()
    eq(retained, (None, None, None, None, "checking", write.mode, write.binding))
    trace["retained"] = retained
    trace["while_checking"] = reject_replacement(db, i, write, deleted=True)
    with psycopg.connect(**cfg, autocommit=True) as checker:
        trace["check"] = operation.check_deleted(
            checker, peer.port, write.op_id, f"{i}-check"
        )
    if write.mode == "lookup":
        eq(trace["check"]["recorded"], "cleared")
    else:
        eq(trace["check"], {"action": "hold"})


def late_reply(cfg, db, peer, a, b, case, i, write, trace):
    trace["before_late"] = snapshot(db, i)
    if case.mode == "blind":
        eq(trace["before_late"]["op"], ("unknown", None))
    else:
        eq(trace["before_late"]["op"][0], "done")
    if case.name == "deleted":
        delete_and_check(cfg, db, peer, i, write, trace)
    peer.release.set()
    trace["late"] = a.receive()
    eq(trace["late"]["status"], 201)
    eq(a.step()["action"], "denied")
    if case.name == "deleted":
        eq(trace["late"]["recorded"], "cleared")
    elif case.mode == "blind":
        eq(trace["late"]["finish"], "stale")
        state = snapshot(db, i)
        eq(state["op"][0], "received")
        eq(state["task"], trace["before_late"]["task"])
        eq(state["events"], trace["before_late"]["events"])
        eq(state["wake_sent"], [])
        trace["after_late"] = state
        trace["reuse"] = b.step()
        eq(trace["reuse"]["action"], "reuse")
    else:
        eq(snapshot(db, i), trace["before_late"])


def reconcile(peer, write, case, trace):
    ledger = peer.audit()
    requests = [r for r in ledger["requests"] if r["op_id"] == write.op_id]
    postings = [p for p in ledger["postings"] if p["business_id"] == write.business_id]
    expected_posts = int(case.name not in ("gate_gap", "revoked"))
    eq(
        [r["method"] for r in requests],
        ["POST"] * expected_posts + ["GET"] * (len(case.statuses) - expected_posts),
    )
    eq(tuple(r["status"] for r in requests), case.statuses)
    eq([r["mode"] for r in requests], [write.mode] * len(requests))
    for r in requests:
        eq(r["business_id"], write.business_id if r["method"] == "POST" else None)
        if r["status"] in (200, 201, 202):
            echo = f"wrong-{write.op_id}" if case.fault == "wrong" else write.op_id
            eq(r["echoed_op"], echo)
    calls = []
    for step in ("first", "late", "check", "recovery", "replay", "reuse"):
        result = trace.get(step, {})
        response = result.get("response", result)
        if response and "request_id" in response:
            calls.append(
                (response["request_id"], response["action"], response["status"])
            )
    eq(calls, [(r["request_id"], r["method"], r["status"]) for r in requests])
    eq(len(postings), expected_posts)
    if postings:
        posting = postings[0]
        eq((posting["op_id"], posting["units"]), (write.op_id, write.units))
        if case.final == "done":
            eq(trace["final"]["op"][1], posting["receipt_id"])
        if case.name == "saved_receipt":
            eq(trace["at_loss"]["op"][1], posting["receipt_id"])
    return requests, postings


def run(cfg, db, peer):
    samples = {"lookup": [], "blind": []}
    initial = []
    expected_requests = []
    expected_postings = []
    for i, case in enumerate(CASES, 1):
        write, trace = trial(cfg, db, peer, i, case)
        requests, postings = reconcile(peer, write, case, trace)
        expected_requests.extend(requests)
        expected_postings.extend(postings)
        log(
            case.name,
            task=i,
            mode=case.mode,
            op_id=write.op_id,
            expected=case.final,
            requests=requests,
            postings=postings,
            **trace,
        )
        if case.name == "lost":
            samples[case.mode].append(trace["recovery"])
            initial.append(trace["first"])
    eq(peer.audit(), {"requests": expected_requests, "postings": expected_postings})
    eq(len({r["request_id"] for r in expected_requests}), len(expected_requests))
    eq(len({p["business_id"] for p in expected_postings}), len(expected_postings))
    log(
        "disconnect_ms",
        samples=[x["elapsed_ms"] for x in initial],
        http_ms=[x["response"]["http_ms"] for x in initial],
    )
    for mode, group in samples.items():
        timings = [x["elapsed_ms"] for x in group]
        eq(len(timings), 5)
        log(
            "recovery_ms",
            mode=mode,
            samples=timings,
            median=statistics.median(timings),
            http_ms=[x.get("http_ms", 0) for x in group],
        )
    submissions = Counter(
        r["business_id"] for r in expected_requests if r["method"] == "POST"
    )
    eq(submissions, Counter(p["business_id"] for p in expected_postings))
    eq(max(submissions.values()), 1)
    return {
        "cases": len(CASES),
        "posts": submissions.total(),
        "queries": len(expected_requests) - submissions.total(),
        "entries": len(expected_postings),
        "max_posts_per_write": max(submissions.values()),
    }


def main():
    profiles = {f"op-{i}": c.fault for i, c in enumerate(CASES, 1)}
    with (
        cluster() as cfg,
        psycopg.connect(**cfg, autocommit=True) as db,
        service(profiles) as peer,
    ):
        db.execute(protocol.DDL)
        db.execute(operation.DDL)
        log(
            "setup",
            utc=datetime.now(UTC),
            observer=os.getpid(),
            peer=peer.pid,
            python=platform.python_version(),
            platform=platform.platform(),
            psycopg=psycopg.__version__,
            postgres=db.execute("SHOW server_version").fetchone()[0],
        )
        summary = run(cfg, db, peer)
    log("summary", **summary)
    log("PASS", shutdown=True)


if __name__ == "__main__":
    main()

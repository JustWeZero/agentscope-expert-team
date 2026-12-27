import json
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
from time import perf_counter_ns

from protocol import act, enqueue

DDL = """
CREATE SEQUENCE operation_number NO CYCLE;
CREATE TABLE live_intent (
    business_id text PRIMARY KEY,
    op_id text NOT NULL UNIQUE DEFAULT ('op-' || nextval('operation_number')),
    UNIQUE(business_id, op_id)
);
CREATE TABLE operation (
    op_id text PRIMARY KEY,
    task_id int UNIQUE REFERENCES task(id),
    business_id text UNIQUE,
    units int,
    mode text NOT NULL CHECK (mode IN ('lookup','blind')),
    binding text NOT NULL,
    phase text NOT NULL DEFAULT 'prepared'
        CHECK (phase IN ('prepared','sending','accepted','unknown','received','done','checking')),
    receipt_id text UNIQUE,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT live_write FOREIGN KEY (business_id,op_id) REFERENCES live_intent(business_id,op_id),
    CHECK ((phase IN ('received','done')) = (receipt_id IS NOT NULL)),
    CHECK (CASE WHEN phase='checking'
        THEN task_id IS NULL AND business_id IS NULL AND units IS NULL
        ELSE task_id IS NOT NULL AND business_id IS NOT NULL AND units > 0 AND units IS NOT NULL END)
);
"""


@dataclass(frozen=True)
class Reference:
    op_id: str
    mode: str
    binding: str


@dataclass(frozen=True)
class Write(Reference):
    business_id: str
    units: int

    def payload(self):
        return {"business_id": self.business_id, "units": self.units}


def prepare(db, task_id, write):
    with db.transaction():
        enqueue(db, task_id)
        db.execute(
            """INSERT INTO operation(op_id,task_id,business_id,units,mode,binding)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                write.op_id,
                task_id,
                write.business_id,
                write.units,
                write.mode,
                write.binding,
            ),
        )


def forget(db, task_id):
    with db.transaction():
        db.execute("SELECT id FROM task WHERE id=%s FOR UPDATE", (task_id,))
        original = db.execute(
            "SELECT op_id FROM operation WHERE task_id=%s FOR UPDATE", (task_id,)
        ).fetchone()
        if original is None:
            return
        db.execute(
            """UPDATE operation SET phase='checking',task_id=NULL,business_id=NULL,
                   units=NULL,changed_at=clock_timestamp()
               WHERE task_id=%s AND phase IN ('sending','unknown','accepted')""",
            (task_id,),
        )
        db.execute("DELETE FROM operation WHERE task_id=%s", (task_id,))
        db.execute("DELETE FROM live_intent WHERE op_id=%s", original)
        db.execute("DELETE FROM outbox WHERE id=%s", (task_id,))
        db.execute("DELETE FROM event WHERE id=%s", (task_id,))
        db.execute("DELETE FROM parent WHERE child=%s", (task_id,))
        db.execute("DELETE FROM task WHERE id=%s", (task_id,))


def decide(db, key, checkpoint):
    with db.transaction():
        db.execute("SELECT id FROM task WHERE id=%s FOR UPDATE", (key[0],))
        row = db.execute(
            """SELECT o.phase,o.op_id,o.mode,o.binding,o.business_id,o.units
               FROM task t JOIN operation o ON t.id=o.task_id
               WHERE (t.id,attempt,rev,stop,epoch,holder)=(%s,%s,%s,%s,%s,%s)
                 AND state='running' AND allowed AND due>clock_timestamp()
               FOR UPDATE OF o""",
            key,
        ).fetchone()
        if row is None:
            return "denied", None
        phase, *fields = row
        write = Write(*fields)
        if phase == "prepared":
            db.execute(
                """UPDATE operation SET phase='sending',changed_at=clock_timestamp()
                   WHERE op_id=%s""",
                (write.op_id,),
            )
            checkpoint("before_send")
            return "POST", write
        if phase == "received":
            return "reuse", write
        if phase == "sending":
            db.execute(
                """UPDATE operation SET phase='unknown',changed_at=clock_timestamp()
                   WHERE op_id=%s""",
                (write.op_id,),
            )
        return ("GET" if write.mode == "lookup" else "hold"), write


def request(port, method, write, request_id):
    client = HTTPConnection("127.0.0.1", port, timeout=12)
    started = perf_counter_ns()
    try:
        body = json.dumps(write.payload()) if method == "POST" else None
        client.request(
            method,
            f"/{write.mode}/ops/{write.op_id}",
            body,
            {"X-Request-Id": request_id, "Content-Type": "application/json"},
        )
        reply = client.getresponse()
        status = reply.status
        data = json.loads(reply.read())
    except (OSError, HTTPException):
        status, data = "disconnect", None
    except ValueError:
        data = None
    finally:
        client.close()
    elapsed = round((perf_counter_ns() - started) / 1e6, 3)
    if isinstance(data, dict) and data.get("op_id") == write.op_id:
        if status == 202:
            return status, elapsed, "accepted", None
        receipt_id = data.get("receipt_id")
        if (
            status == (201 if method == "POST" else 200)
            and isinstance(receipt_id, str)
            and receipt_id
        ):
            if isinstance(write, Write) and not (
                data.get("business_id") == write.business_id
                and type(data.get("units")) is int
                and data["units"] == write.units
            ):
                return status, elapsed, "unknown", None
            return status, elapsed, "received", receipt_id
    return status, elapsed, "unknown", None


def record(db, write, phase, receipt):
    with db.transaction():
        row = db.execute(
            """SELECT phase,receipt_id FROM operation
               WHERE op_id=%s AND mode=%s AND binding=%s FOR UPDATE""",
            (write.op_id, write.mode, write.binding),
        ).fetchone()
        if row is None:
            return "absent"
        current, saved = row
        if current == "checking":
            if receipt:
                db.execute("DELETE FROM operation WHERE op_id=%s", (write.op_id,))
                return "cleared"
            return "checking"
        if saved:
            if receipt and receipt != saved:
                raise ValueError("conflicting receipt")
            return current
        if current == "accepted" and phase == "unknown":
            return current
        db.execute(
            """UPDATE operation SET phase=%s,receipt_id=%s,changed_at=clock_timestamp()
               WHERE op_id=%s AND phase IN ('sending','unknown','accepted')""",
            (phase, receipt, write.op_id),
        )
        return phase


def check_deleted(db, port, op_id, request_id):
    row = db.execute(
        "SELECT op_id,mode,binding FROM operation WHERE op_id=%s AND phase='checking'",
        (op_id,),
    ).fetchone()
    if row is None:
        return {"action": "absent"}
    ref = Reference(*row)
    if ref.mode != "lookup":
        return {"action": "hold"}
    sent = datetime.now(UTC)
    status, wait, phase, receipt = request(port, "GET", ref, request_id)
    return {
        "action": "GET",
        "request_id": request_id,
        "sent_utc": sent,
        "status": status,
        "http_ms": wait,
        "recorded": record(db, ref, phase, receipt),
    }


def finish(db, key, op_id, checkpoint, result):
    with db.transaction():
        if not act(db, key, "done"):
            return "stale"
        n = db.execute(
            """UPDATE operation SET phase='done',changed_at=clock_timestamp()
               WHERE op_id=%s AND task_id=%s AND phase='received'""",
            (op_id, key[0]),
        ).rowcount
        if n != 1:
            raise RuntimeError("missing durable receipt")
        checkpoint("before_commit", result)
    return "done"


def advance(db, port, key, request_id, checkpoint):
    action, write = decide(db, key, checkpoint)
    if action in ("denied", "hold"):
        return {"action": action}
    result = {"action": action}
    if action != "reuse":
        if action == "POST":
            checkpoint("after_gate")
        result["sent_utc"] = datetime.now(UTC)
        status, wait, phase, receipt = request(port, action, write, request_id)
        result.update(request_id=request_id, status=status, http_ms=wait)
        if status == "disconnect":
            checkpoint("disconnected", result)
        phase = record(db, write, phase, receipt)
        result["recorded"] = phase
        if phase != "received":
            return result
    result["finish"] = finish(db, key, write.op_id, checkpoint, result)
    return result

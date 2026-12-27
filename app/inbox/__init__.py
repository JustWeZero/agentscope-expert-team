"""Task messages for the current member and pinned source and recipient attempts."""

import json
from hashlib import sha256
from typing import Literal

from pydantic import model_validator

from app.identity import Rejected
from contracts.tasks import Id, Message, Version, Wire


class Pin(Wire):
    root_id: Id
    instance_id: Id
    task_id: Id
    revision_no: Version
    attempt_no: Version


class Subscribe(Wire):
    recipient_root_id: Id
    mode: Literal["passive", "follow"]
    source: Pin | None = None
    recipient: Pin | None = None


class Send(Wire):
    kind: Literal["publish", "request", "reply"]
    message: Message
    recipient_root_id: Id | None = None
    in_reply_to: Id | None = None
    source: Pin | None = None
    recipient: Pin | None = None

    @model_validator(mode="after")
    def target_matches_kind(self):
        if (self.kind == "reply") != (self.in_reply_to is not None):
            raise ValueError("reply requires an original request")
        if (self.kind == "request") != (self.recipient_root_id is not None):
            raise ValueError("request requires a recipient root")
        if self.kind == "publish" and self.recipient is not None:
            raise ValueError("publish uses subscriptions")
        return self


TARGETS = """
    SELECT r.root_id,r.instance_id,t.task_id,t.revision_no,t.attempt_no,
           CASE WHEN b.available THEN coalesce(c.title,b.name,r.root_id::text) ELSE '已停用' END,
           coalesce(b.available,false)
    FROM root_task r JOIN task t USING(scope_id,root_id,revision_no)
    JOIN conversation c USING(scope_id,conversation_id)
    LEFT JOIN preset_release b USING(scope_id,resource_id,version)
    WHERE r.scope_id=%s AND c.trial_id IS NULL AND r.instance_id IS NOT NULL
      AND t.task_id=(SELECT min(a.task_id) FROM task a WHERE
           (a.scope_id,a.root_id,a.revision_no)=(r.scope_id,r.root_id,r.revision_no))
"""

ITEMS = """
    SELECT d.delivery_id,m.kind,m.message,m.in_reply_to,e.occurred_at,d.received_at,d.read_at,d.follow_up_id,
           sr.root_id,sr.instance_id,st.task_id,st.revision_no,m.source_attempt_no,
           rr.root_id,rr.instance_id,rt.task_id,rt.revision_no,d.recipient_attempt_no,m.source_event_id
    FROM task_message_delivery d JOIN task_message m USING(scope_id,source_event_id)
    JOIN event e ON (e.scope_id,e.task_id,e.attempt_no,e.event_id)=
        (m.scope_id,m.source_task_id,m.source_attempt_no,m.source_event_id)
    JOIN task st ON (st.scope_id,st.task_id)=(m.scope_id,m.source_task_id)
    JOIN root_task sr ON (sr.scope_id,sr.root_id)=(st.scope_id,st.root_id)
    JOIN task rt ON (rt.scope_id,rt.task_id)=(d.scope_id,d.recipient_task_id)
    JOIN root_task rr ON (rr.scope_id,rr.root_id)=(rt.scope_id,rt.root_id)
    WHERE m.scope_id=%s
"""


def missing():
    return Rejected(404, "not_found", "找不到任务消息或任务，请检查当前空间与授权。")


def stale():
    return Rejected(
        409, "stale_message_target", "任务的实例、修订或尝试已变化，请刷新。"
    )


def _pin(row):
    root, instance, task, revision, attempt = row
    return Pin(
        root_id=str(root),
        instance_id=str(instance),
        task_id=str(task),
        revision_no=revision,
        attempt_no=attempt,
    )


def _currents(db, sid, *roots, lock=True):
    records = db.execute(
        TARGETS
        + " AND r.root_id=ANY(%s) ORDER BY t.task_id"
        + (" FOR SHARE OF t,r" if lock else ""),
        (sid, list(roots)),
    ).fetchall()
    current = {row[0]: (_pin(row[:5]), row[6]) for row in records}
    if not set(roots).issubset(current):
        raise missing()
    if not all(available for _, available in current.values()):
        raise Rejected(409, "release_revoked", "任务绑定已停用，请选择可用任务。")
    return {root: pin for root, (pin, _) in current.items()}


def _assert_pins(source, recipient, expected_source, expected_recipient):
    if (expected_source is not None and source != expected_source) or (
        expected_recipient is not None and recipient != expected_recipient
    ):
        raise stale()
    if recipient is not None and source.instance_id == recipient.instance_id:
        raise Rejected(409, "same_message_instance", "请选择其他实例接收此消息。")


def _format(row):
    delivery, kind, text, origin, sent, received, read, follow_up, *pins, event = row
    source = _pin(pins[:5])
    return {
        "id": str(delivery),
        "kind": kind,
        "message": text,
        "in_reply_to": str(origin) if origin else None,
        "sent_at": sent,
        "received_at": received,
        "read_at": read,
        "follow_up_id": str(follow_up) if follow_up else None,
        "source": source,
        "recipient": _pin(pins[5:]),
        "result_ref": {"root_id": source.root_id, "ref": str(event), "version": 1}
        if kind == "result"
        else None,
    }


def _page(items, limit, key):
    return {
        "items": items[:limit],
        "next_after": items[limit - 1][key] if len(items) > limit else None,
    }


def targets(db, sid, after, limit):
    rows = db.execute(
        TARGETS + " AND r.root_id>%s ORDER BY r.root_id LIMIT %s",
        (sid, after, limit + 1),
    )
    return _page(
        [
            _pin(row[:5]).model_dump() | {"name": row[5], "available": row[6]}
            for row in rows
        ],
        limit,
        "root_id",
    )


def messages(db, sid, root, after, limit):
    if root is not None:
        _currents(db, sid, root, lock=False)
    rows = db.execute(
        ITEMS
        + " AND d.delivery_id>%s AND (%s::bigint IS NULL OR %s IN (sr.root_id,rr.root_id)) ORDER BY d.delivery_id LIMIT %s",
        (sid, after, root, root, limit + 1),
    )
    return _page([_format(row) for row in rows], limit, "id")


def _message(db, sid, delivery):
    row = db.execute(ITEMS + " AND d.delivery_id=%s", (sid, delivery)).fetchone()
    if row is None:
        raise missing()
    return _format(row)


def read(db, sid, delivery):
    if not db.execute(
        "UPDATE task_message_delivery SET read_at=coalesce(read_at,clock_timestamp()) WHERE (scope_id,delivery_id)=(%s,%s)",
        (sid, delivery),
    ).rowcount:
        raise missing()
    return _message(db, sid, delivery)


def subscriptions(db, sid, root):
    _currents(db, sid, root, lock=False)
    rows = db.execute(
        """SELECT sr.root_id,sr.instance_id,st.task_id,st.revision_no,s.source_attempt_no,
                                  rr.root_id,rr.instance_id,rt.task_id,rt.revision_no,s.recipient_attempt_no,s.mode
                           FROM task_message_subscription s
                           JOIN task st ON (st.scope_id,st.task_id)=(s.scope_id,s.source_task_id)
                           JOIN root_task sr ON (sr.scope_id,sr.root_id)=(s.scope_id,s.source_root_id)
                           JOIN task rt ON (rt.scope_id,rt.task_id)=(s.scope_id,s.recipient_task_id)
                           JOIN root_task rr ON (rr.scope_id,rr.root_id)=(s.scope_id,s.recipient_root_id)
                           WHERE (s.scope_id,s.source_root_id)=(%s,%s)
                             AND (st.revision_no,st.attempt_no)=(sr.revision_no,s.source_attempt_no)
                             AND (rt.revision_no,rt.attempt_no)=(rr.revision_no,s.recipient_attempt_no)
                           ORDER BY s.recipient_root_id""",
        (sid, root),
    )
    return {
        "items": [
            {"source": _pin(row[:5]), "recipient": _pin(row[5:10]), "mode": row[10]}
            for row in rows
        ]
    }


def subscribe(db, sid, root, body):
    target = int(body.recipient_root_id)
    current = _currents(db, sid, root, target)
    source, recipient = current[root], current[target]
    _assert_pins(source, recipient, body.source, body.recipient)
    db.execute(
        """INSERT INTO task_message_subscription(scope_id,source_root_id,recipient_root_id,
            source_task_id,source_attempt_no,recipient_task_id,recipient_attempt_no,mode)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(scope_id,source_root_id,recipient_root_id) DO UPDATE SET
        (source_task_id,source_attempt_no,recipient_task_id,recipient_attempt_no,mode)=
        (excluded.source_task_id,excluded.source_attempt_no,excluded.recipient_task_id,excluded.recipient_attempt_no,excluded.mode)""",
        (
            sid,
            root,
            target,
            int(source.task_id),
            source.attempt_no,
            int(recipient.task_id),
            recipient.attempt_no,
            body.mode,
        ),
    )
    if body.mode == "follow":
        db.execute(
            """SELECT inbox_enqueue(d.scope_id,d.delivery_id) FROM task_message_delivery d
            JOIN task_message m USING(scope_id,source_event_id) WHERE d.scope_id=%s AND m.kind='result'
            AND (m.source_task_id,m.source_attempt_no,d.recipient_task_id,d.recipient_attempt_no)=(%s,%s,%s,%s)
            AND d.follow_up_id IS NULL AND d.read_at IS NULL ORDER BY d.delivery_id""",
            (
                sid,
                int(source.task_id),
                source.attempt_no,
                int(recipient.task_id),
                recipient.attempt_no,
            ),
        )
    return {"source": source, "recipient": recipient, "mode": body.mode}


def unsubscribe(db, sid, root, recipient):
    _currents(db, sid, root, lock=False)
    db.execute(
        "DELETE FROM task_message_subscription WHERE (scope_id,source_root_id,recipient_root_id)=(%s,%s,%s)",
        (sid, root, recipient),
    )


def _deliver(db, sid, event, recipient):
    db.execute(
        """INSERT INTO task_message_delivery(scope_id,source_event_id,recipient_instance_id,recipient_task_id,recipient_attempt_no)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (
            sid,
            event,
            int(recipient.instance_id),
            int(recipient.task_id),
            recipient.attempt_no,
        ),
    )


def _fanout(db, sid, event, source):
    db.execute(
        """INSERT INTO task_message_delivery(scope_id,source_event_id,recipient_instance_id,recipient_task_id,recipient_attempt_no)
        SELECT ts.scope_id,%s,r.instance_id,t.task_id,t.attempt_no FROM task_message_subscription ts
        JOIN task t ON (t.scope_id,t.task_id,t.attempt_no)=(ts.scope_id,ts.recipient_task_id,ts.recipient_attempt_no)
        JOIN root_task r ON (r.scope_id,r.root_id,r.revision_no)=(t.scope_id,t.root_id,t.revision_no)
        WHERE (ts.scope_id,ts.source_task_id,ts.source_attempt_no)=(%s,%s,%s)
        ORDER BY r.instance_id,ts.recipient_root_id ON CONFLICT DO NOTHING""",
        (event, sid, int(source.task_id), source.attempt_no),
    )


def _sent_items(db, sid, event):
    return {
        "items": [
            _format(row)
            for row in db.execute(
                ITEMS + " AND m.source_event_id=%s ORDER BY d.delivery_id", (sid, event)
            )
        ]
    }


def send(db, sid, root, body, key):
    key_hash = sha256(key.encode("ascii")).digest()
    digest = sha256(
        json.dumps(
            [root, body.model_dump(mode="json")],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).digest()
    # Serialize the same key before checking current attempts. No business action is replayed.
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended('task-message:' || %s::text || ':' || %s,0))",
        (sid, key),
    )
    saved = db.execute(
        "SELECT source_event_id,input_hash,kind FROM task_message WHERE (scope_id,key_hash)=(%s,%s)",
        (sid, key_hash),
    ).fetchone()
    if saved:
        if saved[1] != digest:
            raise Rejected(409, "idempotency_conflict", "消息键已用于其他内容。")
        replay = _sent_items(db, sid, saved[0])
        if saved[2] != "publish" and not replay["items"]:
            raise missing()
        return replay

    source, recipient = None, None
    original = int(body.in_reply_to) if body.in_reply_to else None
    if original:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('task-message-reply:' || %s::text || ':' || %s::text,0))",
            (sid, original),
        )
        incoming = _message(db, sid, original)
        destination = incoming["recipient"]
        if incoming["kind"] != "request" or int(destination.root_id) != root:
            raise missing()
        sender = incoming["source"]
        current = _currents(db, sid, root, int(sender.root_id))
        source, recipient = current[root], current[int(sender.root_id)]
        _assert_pins(source, recipient, destination, sender)
        if db.execute(
            "SELECT 1 FROM task_message WHERE (scope_id,in_reply_to)=(%s,%s)",
            (sid, original),
        ).fetchone():
            raise Rejected(409, "request_already_replied", "该定向请求已有回复。")
    elif body.recipient_root_id:
        target = int(body.recipient_root_id)
        current = _currents(db, sid, root, target)
        source, recipient = current[root], current[target]
    else:
        source = _currents(db, sid, root)[root]
    _assert_pins(source, recipient, body.source, body.recipient)

    event = db.execute(
        """INSERT INTO event(scope_id,task_id,attempt_no,kind)
        VALUES(%s,%s,%s,'message.sent') RETURNING event_id""",
        (sid, int(source.task_id), source.attempt_no),
    ).fetchone()[0]
    created = db.execute(
        """INSERT INTO task_message(scope_id,source_task_id,source_attempt_no,source_event_id,kind,message,key_hash,input_hash,in_reply_to)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (scope_id,key_hash) DO NOTHING""",
        (
            sid,
            int(source.task_id),
            source.attempt_no,
            event,
            body.kind,
            body.message,
            key_hash,
            digest,
            original,
        ),
    )
    if not created.rowcount:
        raise missing()
    if recipient is None:
        _fanout(db, sid, event, source)
    else:
        _deliver(db, sid, event, recipient)
    return _sent_items(db, sid, event)

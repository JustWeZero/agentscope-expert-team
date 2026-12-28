"""Versioned summaries of formal, completed root exchanges in one instance."""

import json
from dataclasses import dataclass
from hashlib import sha256


@dataclass(frozen=True)
class History:
    scope: int
    instance: int
    resource: int
    version: int
    generation: int
    summary: str | None
    through: int
    rows: tuple[tuple[int, int, str, str], ...]

    @property
    def delta(self):
        return tuple(row for row in self.rows if row[0] > self.through)


def _digest(rows):
    return sha256(json.dumps(rows, ensure_ascii=False).encode()).digest()


def _rows(db, scope, instance, resource, version, through):
    return tuple(
        db.execute(
            """SELECT root_id,revision_no,message,answer FROM visible_exchange
           WHERE (scope_id,instance_id,resource_id,version)=(%s,%s,%s,%s)
             AND root_id<=%s ORDER BY root_id""",
            (scope, instance, resource, version, through),
        ).fetchall()
    )


def read(db, scope, instance, resource, version, root):
    rows = _rows(db, scope, instance, resource, version, root - 1)
    # Recovery must see the same prefix even if a background job finished
    # while this task was running.
    cached = db.execute(
        """SELECT generation,through_root,source_hash,body FROM instance_digest
           WHERE scope_id=%s AND instance_id=%s AND through_root<%s AND saved_at<=(
             SELECT min(e.occurred_at) FROM event e JOIN task t USING(scope_id,task_id)
             WHERE t.scope_id=%s AND t.root_id=%s AND e.kind='task.submitted')
           ORDER BY generation DESC LIMIT 1""",
        (scope, instance, root, scope, root),
    ).fetchone()
    generation, through, fingerprint, summary = cached or (0, 0, None, None)
    if cached and _digest([r for r in rows if r[0] <= through]) != fingerprint:
        through, summary = 0, None
    return History(
        scope, instance, resource, version, generation, summary, through, rows
    )


def publish(db, source: History, through: int, body: str):
    prefix = tuple(r for r in source.rows if r[0] <= through)
    if (
        not prefix
        or prefix[-1][0] != through
        or through <= source.through
        or not body.strip()
    ):
        return False
    current = _rows(
        db, source.scope, source.instance, source.resource, source.version, through
    )
    if current != prefix:
        return False
    return (
        db.execute(
            """INSERT INTO instance_digest(scope_id,instance_id,generation,through_root,source_hash,body)
           VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                source.scope,
                source.instance,
                source.generation + 1,
                through,
                _digest(prefix),
                body,
            ),
        ).rowcount
        == 1
    )

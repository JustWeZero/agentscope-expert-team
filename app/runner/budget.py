"""Count new intents atomically with step.next, including across recovery."""


class Budget:
    def __init__(self, turn):
        self.turn = turn
        self.used = 0
        self.reserved = None

    def restore(self, snapshot, steps):
        row = self.turn.db.execute(
            """SELECT b.used,b.max_steps,b.active_ms,
                      b.carried_steps +
                        (SELECT count(*) FROM step s WHERE (s.scope_id,s.task_id)=(b.scope_id,b.task_id)
                          AND s.attempt_no<%s AND s.call_path='root')
               FROM execution_budget b WHERE (b.scope_id,b.task_id)=(%s,%s) AND b.stopped_at IS NULL""",
            (self.turn.key[2], *self.turn.key[:2]),
        ).fetchone()
        sealed = snapshot.step if snapshot else 0
        if not row or row[0] != steps + row[3] or steps not in (sealed, sealed + 1):
            raise ValueError("missing or inconsistent step count")
        self.used, old_steps, old_ms, carried = row
        if snapshot:
            state = snapshot.state
            # Check old checkpoint integrity without applying its former deadline.
            if state.remaining is not None or state.remaining_ms is not None:
                if (
                    old_steps is None or old_ms is None
                    or state.remaining != old_steps - sealed - carried
                    or state.remaining_ms is None or state.remaining_ms > old_ms
                ):
                    raise ValueError("inconsistent legacy checkpoint budget")
        if steps > sealed:
            self.reserved = steps

    def charge(self, scope):
        row = self.turn.db.execute(
            """INSERT INTO execution_budget AS b(scope_id,task_id)
               VALUES(%s,%s)
               ON CONFLICT(scope_id,task_id) DO UPDATE SET used=b.used+1
               WHERE b.stopped_at IS NULL RETURNING used""",
            self.turn.key[:2],
        ).fetchone()
        if not row:
            raise ValueError("cannot charge a stopped task")
        self.used = row[0]

    def stamp(self, state):
        state.remaining = state.remaining_ms = None

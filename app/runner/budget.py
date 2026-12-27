"""Charge each new intent under the same transaction as step.next consumption."""

from time import monotonic


class Exhausted(Exception):
    pass


class Budget:
    def __init__(self, turn, max_steps=12, active_ms=180000):
        self.turn = turn
        self.max_steps = max_steps
        self.active_ms = active_ms
        self.deadline = None
        self.used = 0

    def charge(self, scope):
        # The DB clock spans interrupted drivers. Only a newly inserted step
        # gets here. If denied, roll back both the intent and outbox consumption.
        now = monotonic()
        row = self.turn.db.execute(
            """INSERT INTO execution_budget AS b(scope_id,task_id,max_steps,active_ms)
               VALUES(%s,%s,%s,%s)
               ON CONFLICT(scope_id,task_id) DO UPDATE SET used=b.used+1
               WHERE b.used<b.max_steps AND b.stopped_at IS NULL
                 AND b.started_at+b.active_ms*interval '1 ms'>clock_timestamp()
               RETURNING max_steps,used,active_ms-extract(epoch FROM clock_timestamp()-started_at)*1000""",
            (*self.turn.key[:2], self.max_steps, self.active_ms),
        ).fetchone()
        if not row:
            raise Exhausted
        self.max_steps, self.used, ms = row
        self.deadline = now + float(ms) / 1000

    def check(self):
        if self.deadline is not None and monotonic() >= self.deadline:
            raise Exhausted

    def stamp(self, state):
        state.remaining = self.max_steps - self.used
        state.remaining_ms = max(0, int((self.deadline - monotonic()) * 1000))

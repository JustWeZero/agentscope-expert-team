"""Recheck the trial plan inside the current lease transaction."""


def current_plan(turn) -> bool:
    # The expert version is fixed by the dispatch. Older resources predate trials.
    row = turn.db.execute(
        """SELECT to_jsonb(r)->>'trial_id' FROM resource r
             WHERE (scope_id,resource_id)=(%s,%s)""",
        (turn.key[0], int(turn.msg.resource_id)),
    ).fetchone()
    if not row:
        return False
    if row[0] is None:
        return True
    return (
        turn.db.execute(
            """SELECT 1 FROM agent_trial_receipt r JOIN agent_trial_plan p USING(scope_id,plan_id)
           WHERE (r.scope_id,r.trial_id,r.root_id)=(%s,%s,%s)
             AND p.expires_at>clock_timestamp()""",
            (turn.key[0], int(row[0]), int(turn.msg.root_id)),
        ).fetchone()
        is not None
    )

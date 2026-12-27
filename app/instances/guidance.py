"""Claim queued guidance with the exact durable model request that uses it."""

from hashlib import sha256

from contracts.models import Blocked


def queued(db, msg, through=None):
    rows = db.execute(
        """SELECT input_id,message FROM instance_input WHERE
           (scope_id,root_id,task_id,revision_no,attempt_no,stop_epoch)=(%s,%s,%s,%s,%s,%s)
           AND kind='guide' AND state='queued' AND (%s::bigint IS NULL OR input_id<=%s) ORDER BY input_id""",
        (
            int(msg.scope_id),
            int(msg.root_id),
            int(msg.task_id),
            msg.revision_no,
            msg.attempt_no,
            int(msg.stop_epoch),
            through,
            through,
        ),
    )
    return tuple((str(key), text) for key, text in rows)


def sealed(db, request_id):
    return tuple(
        (str(key), text)
        for key, text in db.execute(
            "SELECT input_id,message FROM instance_input WHERE applied_request_id=%s ORDER BY input_id",
            (request_id,),
        )
    )


def validate_final(db, msg, prompt):
    row = db.execute(
        """SELECT g.through_input_id,m.response_hash
           FROM guide_finalization g JOIN model_call m USING(scope_id,task_id,attempt_no,step_no,request_id)
           WHERE (g.scope_id,g.task_id,g.attempt_no,g.step_no)=(%s,%s,%s,%s)
             AND m.outcome='completed' AND m.request_no=%s AND m.call_path=%s""",
        (
            int(msg.scope_id),
            int(msg.task_id),
            msg.attempt_no,
            prompt.step_no - 1,
            prompt.request_no - 1,
            prompt.call_path,
        ),
    ).fetchone()
    if (
        not row
        or sha256(prompt.final_draft.encode()).digest() != row[1]
        or queued(db, msg, row[0]) != prompt.guides
    ):
        raise Blocked("ledger_conflict")


def authorize_final(db, scope, msg, expert):
    from app.tools import visible

    args = (scope.scope_id, int(msg.task_id), msg.attempt_no)
    used = set(
        db.execute(
            """SELECT DISTINCT source_id,source_version FROM tool_call
        WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s)""",
            args,
        ).fetchall()
    )
    if used and (
        not used
        <= {
            (binding.id, binding.version)
            for binding in visible(db, scope, expert, msg).values()
        }
        or not db.execute("SELECT guide_results_available(%s,%s,%s)", args).fetchone()[
            0
        ]
    ):
        raise Blocked("binding_revoked")


def claim(db, msg, prompt, request_id):
    if not prompt.guides:
        return
    if prompt.retry_of is not None:
        if sealed(db, prompt.retry_of) != prompt.guides:
            raise Blocked("ledger_conflict")
        return
    rows = db.execute(
        """UPDATE instance_input SET state='applied',applied_request_id=%s
           WHERE (scope_id,root_id,task_id,revision_no,attempt_no,stop_epoch)=(%s,%s,%s,%s,%s,%s)
             AND kind='guide' AND state='queued' AND input_id=ANY(%s)
           RETURNING input_id,message""",
        (
            request_id,
            int(msg.scope_id),
            int(msg.root_id),
            int(msg.task_id),
            msg.revision_no,
            msg.attempt_no,
            int(msg.stop_epoch),
            [int(key) for key, _ in prompt.guides],
        ),
    )
    selected = {str(key): text for key, text in rows}
    if selected != dict(prompt.guides):
        raise Blocked("ledger_conflict")

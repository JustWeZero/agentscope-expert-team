"""Claim queued guidance with the exact durable model request that uses it."""

from contracts.models import Blocked


def queued(db, msg):
    rows = db.execute(
        """SELECT input_id,message FROM instance_input WHERE
           (scope_id,root_id,task_id,revision_no,attempt_no,stop_epoch)=(%s,%s,%s,%s,%s,%s)
           AND kind='guide' AND state='queued' ORDER BY input_id""",
        (
            int(msg.scope_id),
            int(msg.root_id),
            int(msg.task_id),
            msg.revision_no,
            msg.attempt_no,
            int(msg.stop_epoch),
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

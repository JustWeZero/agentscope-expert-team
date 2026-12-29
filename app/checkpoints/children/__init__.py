from hashlib import sha256

from app import tools
from app.checkpoints import Blocked, State
from app.checkpoints.payload import encode


def path_for(reply_id, call_id):
    return "child_" + sha256(encode(["root", reply_id, call_id])).hexdigest()[:48]


def reserve(turn, checkpoint, reply_id, call_id, arguments):
    path = path_for(reply_id, call_id)

    def record(scope):
        turn.db.execute(
            """INSERT INTO execution_child
              (scope_id,task_id,attempt_no,parent_path,child_path,reply_id,call_id)
              VALUES (%s,%s,%s,'root',%s,%s,%s)""",
            (*turn.key, path, reply_id, call_id),
        )

    checkpoint.begin(1, sha256(encode(arguments)).digest(), path, on_begin=record)
    return path


def seal_handle(turn, checkpoint, path, job_id):
    def record(scope):
        if (
            turn.db.execute(
                """UPDATE execution_child SET job_id=%s
               WHERE (scope_id,task_id,attempt_no,child_path)=(%s,%s,%s,%s) AND job_id IS NULL""",
                (job_id, *turn.key, path),
            ).rowcount
            != 1
        ):
            raise Blocked("conflicting child job")

    checkpoint.save(
        1,
        {},
        State(
            context={"job_id": str(job_id)},
            results={},
            pending=[],
            watermark=int(turn.msg.event_id),
        ),
        path,
        on_publish=record,
    )


def job(turn, path):
    row = turn.db.execute(
        """SELECT job_id,delivered_step FROM execution_child
           WHERE (scope_id,task_id,attempt_no,parent_path,child_path)=(%s,%s,%s,'root',%s)""",
        (*turn.key, path),
    ).fetchone()
    if row is None or row[0] is None:
        raise tools.Denied
    return row


def delivered(turn, path, step):
    if (
        turn.db.execute(
            """UPDATE execution_child c SET delivered_step=%s,delivered_wait_version=(
               SELECT max(i.wait_version) FROM execution_wait_item i WHERE
                 (i.scope_id,i.task_id,i.attempt_no,i.job_id)=(c.scope_id,c.task_id,c.attempt_no,c.job_id))
           WHERE (scope_id,task_id,attempt_no,child_path)=(%s,%s,%s,%s)
             AND delivered_step IS NULL AND job_id IS NOT NULL""",
            (step, *turn.key, path),
        ).rowcount
        != 1
    ):
        raise Blocked("conflicting child delivery")

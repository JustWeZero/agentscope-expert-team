from hashlib import sha256
from uuid import UUID

from app import tools
from app.checkpoints import Blocked, State
from app.checkpoints import children
from app.tools.results import clean


def _authorize(turn, scope, name):
    binding = turn.tools.get(name)
    if binding is None:
        raise tools.Denied
    tools.authorize(turn, scope, binding)


async def start(turn, checkpoint, reply_id, call_id, arguments):
    from app.jobs import native as jobs

    if checkpoint is None or checkpoint.store is None:
        raise tools.Denied
    with turn.authorized() as scope:
        for name in ("start_job", "read_job", "start_job_child", "read_job_child"):
            _authorize(turn, scope, name)
    path = children.reserve(turn, checkpoint, reply_id, call_id, arguments)
    saved = checkpoint.restore(path)
    handle = await jobs.start(
        turn,
        arguments,
        reply_id=reply_id,
        call_id=call_id,
        call_path=path,
        step_no=1,
    )
    if handle.get("kind") != "job_handle":
        return handle
    job_id = UUID(handle["job_id"])
    if saved:
        with turn.authorized():
            expected, _ = children.job(turn, path)
        if expected != job_id or saved.state.context.get("job_id") != str(job_id):
            raise Blocked("child handle mismatch")
    else:
        children.seal_handle(turn, checkpoint, path, job_id)
    return {"kind": "child_handle", "child_id": path, "state": "accepted"}


def pending(turn, scope, query):
    from app.jobs import native as jobs

    _authorize(turn, scope, "read_job")
    job_id, delivered = children.job(turn, query.child_id)
    if delivered is not None:
        raise tools.Denied
    return None if jobs.available(turn, scope, job_id, call_path=query.child_id) else job_id


async def read(turn, checkpoint, query, *, allow_delivered=False):
    from app.jobs import native as jobs

    path = query.child_id
    with turn.authorized() as scope:
        _authorize(turn, scope, "read_job")
        job_id, delivered = children.job(turn, path)
        if delivered is not None and not allow_delivered:
            raise tools.Denied
    key = str(job_id)
    saved = checkpoint.restore(path)
    if not saved or saved.state.context.get("job_id") != key:
        raise Blocked("unverified child job")
    checkpoint.begin(2, sha256(key.encode()).digest(), path)
    result = await jobs.read(turn, job_id, call_path=path)
    if saved.step == 2:
        sealed = saved.state.results.get(key)
        if (
            not isinstance(sealed, dict)
            or sealed.get("version") != result.get("version")
            or sealed.get("error") != result.get("error")
        ):
            raise tools.Denied
        return sealed
    if result.get("kind") == "job_result":
        text = result["text"]
        size = len(text)
        cursor = result.pop("next_cursor")
        while cursor:
            page = await jobs.read(turn, job_id, call_path=path, cursor=cursor)
            if page.get("version") != result["version"]:
                raise tools.Denied
            text += page["text"][: max(0, 12000 - len(text))]
            size += len(page["text"])
            cursor = page["next_cursor"]
        result["text"] = text
        if size > len(text):
            result.update(truncated=True, total=size)
    safe = clean(result)
    checkpoint.save(
        2,
        {},
        State(
            context={"job_id": key},
            results={key: safe},
            pending=[],
            watermark=int(turn.msg.event_id),
        ),
        path,
    )
    return safe

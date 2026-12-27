"""SSE for one task or an entire conversation, from the last applied event."""

import asyncio
from time import monotonic

from fastapi.responses import StreamingResponse

from app.identity import Rejected
from app.tasks.queries import events
from contracts.tasks import StreamEvent, StreamReset

TERMINAL = {"task.done", "task.failed", "task.cancelled"}


def stream(request, session, root_id, after, *, conversation=False):
    def read(cursor, original=None):
        with session(request, "after") as (db, scope):
            if original is not None and original != scope:
                raise Rejected(403, "forbidden", "工作空间已变化。")
            return scope, events(
                db, scope, int(root_id), int(cursor), 50, conversation=conversation
            )

    scope, initial = read(after)

    async def batches():
        page = initial
        previous = after
        heartbeat = monotonic()
        frames = [": connected\n\n"]
        while True:
            # Send the authorized page together. After a slow client resumes,
            # recheck access before sending any further task content.
            for item in page.events:
                fields = item.model_dump()
                if not conversation:
                    fields["root_id"] = root_id
                data = StreamEvent(**fields, v=1, previous=previous)
                frames.append(
                    f"id: {item.event_id}\nevent: task\ndata: {data.model_dump_json()}\n\n"
                )
                if not conversation and item.kind in TERMINAL:
                    yield "".join(frames)
                    return
                previous = item.event_id
            if frames:
                yield "".join(frames)
                frames = []
            if not page.has_more:
                if monotonic() - heartbeat >= 10:
                    yield ": heartbeat\n\n"
                    heartbeat = monotonic()
                await asyncio.sleep(0.15)
            try:
                _, page = await asyncio.to_thread(read, previous, scope)
            except Rejected as exc:
                code = (
                    "cursor_invalid" if exc.code == "cursor_invalid" else "access_lost"
                )
                reset = StreamReset(v=1, code=code)
                yield f"event: reset\ndata: {reset.model_dump_json()}\n\n"
                return

    return StreamingResponse(
        batches(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )

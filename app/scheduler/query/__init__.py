import asyncio
import logging

import psycopg

from app.jobs import poll
from app.jobs.throttle import connector
from app.storage import Scope

_LOG = logging.getLogger(__name__)


async def run_once(db, *, clock: poll.Clock | None = None) -> bool:
    """Process a deadline or one due query using an idle autocommit connection."""
    current = poll.now(db, clock)
    (last,) = db.execute("SELECT last_workspace FROM job_rotation WHERE singleton").fetchone()
    candidates = db.execute(
        """SELECT c.job_id,c.scope_id,c.org_id,c.workspace_id,c.principal_id,c.connection_id,c.deadline_at
           FROM job_poll_candidates c LEFT JOIN job_connector j USING(connection_id)
           WHERE c.deadline_at<=%s OR (
               c.next_poll_at<=%s AND (c.poll_until IS NULL OR c.poll_until<=%s)
               AND (j.last_started IS NULL OR j.last_started<=%s)
               AND (j.blocked_until IS NULL OR j.blocked_until<=%s)
           )
           ORDER BY c.deadline_at>%s, coalesce(c.workspace_id<=%s,false),
                    c.workspace_id,c.next_poll_at,c.job_id""",
        (
            current,
            current,
            current,
            current - poll.QUERY_SPACING,
            current,
            current,
            last,
        ),
    ).fetchall()
    for identifier, sid, org, workspace, principal, connection, deadline in candidates:
        item = poll.Candidate(identifier, Scope(sid, org, workspace, principal), connection, deadline)
        try:
            if deadline <= current:
                if poll.expire(db, item, clock):
                    return True
                continue
            with connector(db, connection) as locked:
                if not locked or not (token := poll.claim(db, item, last, clock)):
                    continue
                succeeded = await poll.query(db, item, token, clock)
            if succeeded:
                from app.jobs import results

                await results.prefetch(db, item.scope, item.job_id)
            return True
        except PermissionError:
            continue
    return False


async def run(connect, *, slots=4, interval=0.25) -> None:
    """Start staggered tasks with private connections and no executor lease."""
    if slots < 1 or interval <= 0:
        raise ValueError("invalid query pool configuration")

    async def worker(slot):
        await asyncio.sleep(interval * slot / slots)
        while True:
            try:
                with connect() as db:
                    while True:
                        await run_once(db)
                        await asyncio.sleep(interval)
            except psycopg.OperationalError:
                _LOG.warning("External job query database unavailable.")
                await asyncio.sleep(interval)

    async with asyncio.TaskGroup() as group:
        for slot in range(slots):
            group.create_task(worker(slot))

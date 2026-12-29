import asyncio
from contextlib import asynccontextmanager, contextmanager

from app.connectors.security.network import RateLimited
from app.identity import Rejected
from app.jobs.poll import QUERY_SPACING, now, retry_delay


@contextmanager
def connector(db, connection_id):
    # Session locks survive the short admission transaction and release on connection loss.
    params = (f"aet:job-query:{connection_id}",)
    (locked,) = db.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0))", params).fetchone()
    try:
        yield locked
    finally:
        if locked and not db.closed:
            db.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", params)


@asynccontextmanager
async def verification(db, connection_id):
    connection_id = int(connection_id)
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        with connector(db, connection_id) as locked:
            if locked:
                db.execute(
                    "INSERT INTO job_connector(connection_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (connection_id,),
                )
                (delay,) = db.execute(
                    """SELECT greatest(blocked_until,last_started+interval '1 second')-clock_timestamp()
                       FROM job_connector WHERE connection_id=%s""",
                    (connection_id,),
                ).fetchone()
                if delay and delay.total_seconds() > 0:
                    if delay.total_seconds() > 2:
                        break
                    await asyncio.sleep(delay.total_seconds())
                try:
                    yield
                except RateLimited as exc:
                    current = now(db)
                    backoff = max(QUERY_SPACING, retry_delay(exc.retry_after, current))
                    db.execute(
                        "UPDATE job_connector SET blocked_until=greatest(blocked_until,%s) WHERE connection_id=%s",
                        (current + backoff, connection_id),
                    )
                    raise
                finally:
                    db.execute(
                        "UPDATE job_connector SET last_started=clock_timestamp() WHERE connection_id=%s",
                        (connection_id,),
                    )
                return
        await asyncio.sleep(0.05)
    raise Rejected(429, "query_deferred", "原连接正在查询或限流，请稍后重试。")

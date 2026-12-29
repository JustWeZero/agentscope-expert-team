import asyncio
import logging

import psycopg

from app.jobs.results import prefetch
from app.storage import Scope, scoped

log = logging.getLogger(__name__)


async def sweep_cache(connect):
    while True:
        try:
            with connect() as db:
                rows = db.execute(
                    """SELECT job_id,scope_id,org_id,workspace_id,principal_id FROM job_prefetch_candidates
                       ORDER BY prefetch_after LIMIT 8"""
                ).fetchall()
                for job_id, *identity in rows:
                    scope = Scope(*identity)
                    with scoped(db, scope):
                        claimed = db.execute(
                            """UPDATE external_job SET prefetch_after=clock_timestamp()+interval '30 seconds'
                               WHERE job_id=%s AND prefetch_after<=clock_timestamp()""",
                            (job_id,),
                        ).rowcount
                    if claimed:
                        await prefetch(db, scope, job_id)
        except (psycopg.Error, PermissionError) as exc:
            log.warning("Job prefetch failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)

"""Read-only deployment health. Views exclude credentials, prompts and model output."""

import os
from datetime import UTC, datetime

from botocore.exceptions import BotoCoreError, ClientError
from psycopg.rows import dict_row

from app.conversations.files import store
from app.identity import Rejected
from contracts.agents import TeamBudget


def storage_ready():
    try:
        objects = store()
        objects.client.head_bucket(Bucket=objects.bucket)
        return True
    except (BotoCoreError, ClientError, OSError, Rejected):
        return False


def status(db, *, details=False):
    thresholds = int(os.getenv("AET_SLOW_MS", "15000"))
    with db.transaction(), db.cursor(row_factory=dict_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute("SET LOCAL statement_timeout = '3s'")
        row = cur.execute("""
            SELECT count(*) AS slots, count(DISTINCT pool_id) AS pools,
                   NOT EXISTS (SELECT FROM deployment_queue WHERE enabled AND NOT compatible)
                   AS routes_ready FROM deployment_slots
        """).fetchone()
        admission = os.getenv("TASK_ADMISSION_OPEN") == "1"
        if os.getenv("AET_DEPLOYMENT") == "compose":
            admission = (
                admission
                and cur.execute(
                    "SELECT accepting FROM deployment_admission WHERE singleton"
                ).fetchone()["accepting"]
            )
        if details:
            queues = cur.execute("""
                SELECT * FROM deployment_queue ORDER BY compatible, workspace_id
            """).fetchall()
            activity = cur.execute("SELECT * FROM deployment_activity").fetchone()
            usage = cur.execute(
                """
                SELECT count(*) AS calls, count(*) FILTER (WHERE outcome='sending') AS in_flight,
                       count(*) FILTER (WHERE elapsed_ms>=%s) AS slow,
                       coalesce(round(max(elapsed_ms)),0)::bigint AS longest_ms,
                       sum(input_tokens)::bigint AS input_tokens,
                       sum(output_tokens)::bigint AS output_tokens,
                       count(*) FILTER (WHERE estimated) AS estimates,
                       count(*) FILTER (WHERE input_tokens IS NULL OR output_tokens IS NULL) AS unreported
                FROM deployment_calls
            """,
                (thresholds,),
            ).fetchone()
            errors = cur.execute("""
                SELECT outcome AS code, count(*) AS count FROM deployment_calls
                WHERE outcome NOT IN ('completed','sending') GROUP BY outcome ORDER BY 2 DESC,1
            """).fetchall()
    objects = storage_ready()
    ready = bool(row["slots"] and row["routes_ready"] and admission and objects)
    if not details:
        return ready
    return dict(
        **row,
        ready=ready,
        storage=objects,
        admission=admission,
        queues=queues,
        activity=activity,
        usage=usage,
        errors=errors,
        slow_ms=thresholds,
        budget=TeamBudget().model_dump(),
        sampled_at=datetime.now(UTC),
    )

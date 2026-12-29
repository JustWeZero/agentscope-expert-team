from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from uuid import UUID, uuid4

from app.connectors import capabilities, security
from app.connectors.security.network import RateLimited
from app.identity import Rejected
from app.jobs import state
from app.storage import Scope, scoped
from contracts.jobs import Status

Clock = Callable[[], datetime]
MAX_QUERY_TIME = timedelta(seconds=65)
QUERY_SPACING = timedelta(seconds=1)


@dataclass(frozen=True)
class Candidate:
    job_id: UUID
    scope: Scope
    connection_id: int
    deadline_at: datetime


class ClaimLost(PermissionError):
    """The query is no longer eligible to contact MCP."""


def now(db, clock: Clock | None = None) -> datetime:
    return clock() if clock is not None else db.execute("SELECT clock_timestamp()").fetchone()[0]


def _rate_blocked(last_started, blocked_until, current) -> bool:
    return (last_started is not None and last_started + QUERY_SPACING > current) or (
        blocked_until is not None and blocked_until > current
    )


def claim(db, candidate, last_workspace, clock=None) -> UUID | None:
    """Claim one due job. The caller holds the connection's session lock."""
    scope = candidate.scope
    with scoped(db, scope):
        current = now(db, clock)
        (latest,) = db.execute(
            "SELECT last_workspace FROM job_rotation WHERE singleton FOR UPDATE"
        ).fetchone()
        if latest != last_workspace:
            return None
        db.execute(
            "INSERT INTO job_connector(connection_id) VALUES (%s) ON CONFLICT DO NOTHING",
            (candidate.connection_id,),
        )
        last_started, blocked_until = db.execute(
            "SELECT last_started,blocked_until FROM job_connector WHERE connection_id=%s",
            (candidate.connection_id,),
        ).fetchone()
        if _rate_blocked(last_started, blocked_until, current):
            return None
        token = uuid4()
        count = db.execute(
            """UPDATE external_job SET poll_token=%s,poll_until=least(deadline_at,%s)
               WHERE job_id=%s AND state IN ('accepted','running')
                 AND next_poll_at<=%s AND deadline_at>%s
                 AND (poll_until IS NULL OR poll_until<=%s)""",
            (
                token,
                current + MAX_QUERY_TIME,
                candidate.job_id,
                current,
                current,
                current,
            ),
        ).rowcount
        if count != 1:
            return None
        db.execute(
            "UPDATE job_rotation SET last_workspace=%s WHERE singleton",
            (scope.workspace_id,),
        )
        return token


def expire(db, candidate, clock=None) -> bool:
    with scoped(db, candidate.scope):
        current = now(db, clock)
        if current < candidate.deadline_at:
            return False
        return state.observe(
            db,
            candidate.job_id,
            "timed_out",
            {},
            error="deadline_exceeded",
        )


def _authorize(db, candidate, token, clock):
    with scoped(db, candidate.scope):
        current = now(db, clock)
        row = db.execute(
            """UPDATE external_job SET poll_count=poll_count+1
               WHERE job_id=%s AND poll_token=%s AND state IN ('accepted','running')
                 AND poll_until>%s AND deadline_at>%s
               RETURNING job_id""",
            (candidate.job_id, token, current, current),
        ).fetchone()
        if (
            not row
            or db.execute(
                """UPDATE job_connector SET last_started=%s WHERE connection_id=%s
               AND (last_started IS NULL OR last_started<=%s)
               AND (blocked_until IS NULL OR blocked_until<=%s)""",
                (current, candidate.connection_id, current - QUERY_SPACING, current),
            ).rowcount
            != 1
        ):
            raise ClaimLost()


def retry_delay(value: str | None, current: datetime) -> timedelta:
    if value:
        if value.isascii() and value.isdecimal() and len(value) <= 10:
            return timedelta(seconds=int(value))
        try:
            when = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return timedelta()
        if when.tzinfo is not None:
            return max(timedelta(), when.astimezone(UTC) - current)
    return timedelta()


def _finish(db, candidate, token, observation, error, retry_after, clock):
    from app.jobs.cancel import reconcile_late

    with scoped(db, candidate.scope):
        current = now(db, clock)
        if retry_after is not None:
            requested = retry_delay(retry_after, current)
            db.execute(
                """UPDATE job_connector SET blocked_until=greatest(blocked_until,%s)
                   WHERE connection_id=%s""",
                (current + max(QUERY_SPACING, requested), candidate.connection_id),
            )
        row = db.execute(
            """SELECT poll_count,failures,deadline_at FROM external_job
               WHERE job_id=%s AND poll_token=%s AND state IN ('accepted','running') FOR UPDATE""",
            (candidate.job_id, token),
        ).fetchone()
        if row is None:
            if observation is not None:
                reconcile_late(db, candidate.job_id, observation)
            return False
        count, failures, deadline = row
        if current >= deadline:
            state.observe(
                db,
                candidate.job_id,
                "timed_out",
                {},
                error="deadline_exceeded",
                poll_token=token,
            )
            if observation is not None:
                reconcile_late(db, candidate.job_id, observation)
            return False
        if observation is not None:
            observed = "running" if observation.state == "accepted" else observation.state
            failure = {
                "failed": "remote_failed",
                "remote_cancelled": "remote_cancelled",
            }.get(observed)
            applied = state.observe(
                db,
                candidate.job_id,
                observed,
                observation.data,
                error=failure,
                poll_token=token,
            )
            if applied and observed != "running":
                return observed == "succeeded"
        failures = failures + 1 if error else 0
        delay = timedelta(seconds=min(30, 2 ** min(failures or max(1, count), 5)))
        db.execute(
            """UPDATE external_job SET poll_token=NULL,poll_until=NULL,
                   failures=%s,error=%s,next_poll_at=least(deadline_at,%s)
               WHERE job_id=%s AND poll_token=%s AND state IN ('accepted','running')""",
            (failures, error, current + delay, candidate.job_id, token),
        )
        return False


async def query(db, candidate: Candidate, token: UUID, clock: Clock | None = None) -> bool:
    from app.jobs import results

    observation: Status | None = None
    error = retry_after = None
    try:
        observation = await results.query(
            db,
            candidate.scope,
            candidate.job_id,
            authorize=lambda: _authorize(db, candidate, token, clock),
        )
    except RateLimited as exc:
        error, retry_after = "query_rate_limited", exc.retry_after or ""
    except ClaimLost:
        error = "query_deferred"
    except (
        security.SecurityError,
        capabilities.ResultUnknown,
        capabilities.ToolFailed,
    ):
        error = "query_unconfirmed"
    except (Rejected, PermissionError, capabilities.CapabilityDenied):
        error = "query_blocked"
    finally:
        succeeded = _finish(db, candidate, token, observation, error, retry_after, clock)
    return succeeded

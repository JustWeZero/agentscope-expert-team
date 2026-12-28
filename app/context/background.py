"""Bounded local extraction. The priority lane never queues behind routine work."""

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

import psycopg

from app.storage import scoped

from .history import History, publish

_lanes = {
    priority: (
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="context-" + priority),
        BoundedSemaphore(8),
    )
    for priority in ("normal", "urgent")
}


def _excerpt(text, size):
    if len(text) <= size:
        return text
    half = (size - 1) // 2
    return text[:half] + "…" + text[-half:]


def extract(source: History, limit: int):
    # Keep the beginning and the correction at the end of long exchanges.
    # Root IDs lead back to the full, unmodified question and answer.
    size = min(8000, max(64, limit // 16))
    lines = [source.summary] if source.summary else []
    for root, _, message, answer in source.delta:
        lines.append(
            f"#{root} 问：{_excerpt(message, size // 3)} 答：{_excerpt(answer, size // 2)}"
        )
    return _excerpt("\n".join(lines), size)


def submit(db, scope, source: History, limit, priority):
    executor, slots = _lanes[priority]
    if not slots.acquire(blocking=False):
        return
    # Use a separate runner session. Neither a lease nor a transaction is
    # held while generating the summary.
    dsn, password = db.info.dsn, db.info.password

    def work():
        try:
            text = extract(source, limit)
            with (
                psycopg.connect(dsn, password=password, autocommit=True) as conn,
                scoped(conn, scope),
            ):
                publish(conn, source, source.rows[-1][0], text)
        except (psycopg.Error, PermissionError, ValueError) as exc:
            logging.getLogger(__name__).warning(
                "Background summary skipped (%s)", type(exc).__name__
            )
        finally:
            slots.release()

    executor.submit(work)

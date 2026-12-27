"""Batch execution boundaries independent of the HTTP and database fixtures."""

import asyncio

import pytest

from app.tools.batch import Invocation, execute


def batch():
    return [
        Invocation(n, {"id": letter}, letter != "C") for n, letter in enumerate("ABCDE")
    ]


def test_group_barrier():
    active = set()
    overlaps = set()

    async def invoke(item):
        overlaps.update((other, item.id) for other in active)
        active.add(item.id)
        await asyncio.sleep(0)
        active.remove(item.id)
        if item.id == "A":
            return {"end": True}
        if item.id == "B":
            return {"error": "tool_error"}
        return item.id

    result = asyncio.run(
        execute(batch(), authorize=lambda _: None, invoke=invoke, limit=5)
    )
    assert result == [{"end": True}, {"error": "tool_error"}, "C", "D", "E"]
    assert overlaps == {("A", "B"), ("D", "E")}


def test_authorization_changed():
    async def run():
        settled = asyncio.Event()

        def authorize(item):
            if item.id == "B":
                raise PermissionError

        async def invoke(item):
            assert item.id == "A"
            try:
                await asyncio.Event().wait()
            finally:
                settled.set()

        with pytest.raises(PermissionError):
            await asyncio.wait_for(
                execute(batch(), authorize=authorize, invoke=invoke, limit=2), 1
            )
        assert settled.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("limit", [None, False, -1, 0, 65, 1.5])
def test_bad_limit(limit):
    with pytest.raises(ValueError):
        asyncio.run(execute(batch(), authorize=None, invoke=None, limit=limit))


def test_no_invalid_dispatch():
    items = batch()
    for invalid in ([], items[::-1], [items[0], Invocation(1, items[0].call)]):
        with pytest.raises(ValueError):
            asyncio.run(execute(invalid, authorize=None, invoke=None))

"""Execute approved tools concurrently only within explicitly independent read groups."""

import asyncio
from dataclasses import dataclass


@dataclass(frozen=True)
class Invocation:
    ordinal: int
    call: dict
    independent_read: bool = False

    @property
    def id(self):
        return self.call["id"]


async def execute(items, *, invoke, authorize, cancelled=None, limit=1):
    """Keep original order even when completion order differs. A failure is a result."""
    if type(limit) is not int or not 1 <= limit <= 64:
        raise ValueError("invalid concurrency limit")
    if not items or len({item.id for item in items}) != len(items):
        raise ValueError("missing or duplicate tool call")
    if any(item.ordinal != i for i, item in enumerate(items)):
        raise ValueError("unexpected tool order")

    async def perform(item):
        if cancelled is not None and cancelled():
            raise PermissionError("cancelled")
        authorize(item)
        return await invoke(item)

    results = []
    position = 0
    while position < len(items):
        end = position + 1
        if items[position].independent_read:
            while (
                end < min(position + limit, len(items)) and items[end].independent_read
            ):
                end += 1
        if end == position + 1:
            results.append(await perform(items[position]))
        else:
            jobs = [asyncio.create_task(perform(item)) for item in items[position:end]]
            try:
                results.extend(await asyncio.gather(*jobs))
            finally:
                for job in jobs:
                    if not job.done():
                        job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        position = end
    return results

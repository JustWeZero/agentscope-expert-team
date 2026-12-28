"""Token boundaries include the complete prompt. Original history stays immutable."""

import asyncio

import pytest

from app.context import prepare
from contracts.models import Blocked, Prompt


@pytest.mark.parametrize(
    ("tokens", "jobs", "calls"),
    [
        (3999, [], 0),
        (4000, ["normal"], 0),
        (5999, ["normal"], 0),
        (6000, ["urgent"], 0),
        (6999, ["urgent"], 0),
        (7000, [], 1),
    ],
)
def test_tiers(tokens, jobs, calls):
    prompt = Prompt(
        step_no=1,
        request_no=1,
        purpose="initial",
        message="最后更正",
        history=[("新增明细", "按第一版核对")],
        summary="上次摘要",
    )
    requested, queued = [], []

    async def measure(item):
        return tokens if item.history else 1000

    async def summarize(item):
        requested.append(item)
        assert item.summary == "上次摘要" and "新增明细" in item.message
        assert "最后更正" not in item.message
        return "摘要已更新"

    result, count = asyncio.run(
        prepare(prompt, 10000, measure, summarize, background=queued.append)
    )
    assert queued == jobs and count == len(requested) == calls
    assert result.message == "最后更正"
    if calls:
        assert not result.history and result.summary == "摘要已更新"
    else:
        assert result == prompt


def test_overflow_cannot_discard_current_input():
    prompt = Prompt(
        step_no=1,
        request_no=1,
        purpose="initial",
        message="最新更正",
        history=[("已完成", "答复")],
        guides=(("5", "未决问题"),),
    )

    async def measure(item):
        assert item.message == "最新更正" and item.guides == prompt.guides
        return 10000

    with pytest.raises(Blocked, match="context_full"):
        asyncio.run(prepare(prompt, 10000, measure, None))
    assert prompt.history == (("已完成", "答复"),)

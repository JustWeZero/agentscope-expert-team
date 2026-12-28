"""Compact completed turns only. Keep this task's entire tool transcript intact."""

from contracts.models import Blocked, Prompt


async def prepare(prompt, limit, measure, summarize, *, background=None):
    """Return the effective prompt and number of additional turns summarized."""
    if not limit:
        return prompt, 0
    cost = await measure(prompt)
    reserve = {"high": 448, "medium": 256, "low": 128}.get(prompt.effort, 64)
    if cost * 10 < limit * 7 and cost + reserve <= limit:
        if background and prompt.history and cost * 10 >= limit * 4:
            background("urgent" if cost * 10 >= limit * 6 else "normal")
        return prompt, 0
    bare = prompt.model_copy(update={"history": (), "summary": None})
    if not prompt.history:
        if cost + reserve > limit:
            raise Blocked("context_full")
        return prompt, 0
    if await measure(bare) + reserve > limit:
        raise Blocked("context_full")

    cut = len(prompt.history)
    if cut > 1:
        recent = bare.model_copy(update={"history": prompt.history[-1:]})
        if (await measure(recent) + max(reserve, 256)) * 10 < limit * 7:
            cut -= 1

    # Pack the prior summary and contiguous portions of the older exchanges.
    # A very long single answer can itself span almost the entire window.
    source = "\n".join(f"用户：{q}\n助手：{a}" for q, a in prompt.history[:cut])
    previous = prompt.summary
    step, request = prompt.step_no, prompt.request_no
    while source:
        length = min(len(source), 32000)
        while True:
            chunk = Prompt(
                step_no=step,
                request_no=request,
                call_path=prompt.call_path,
                purpose="summary",
                message=source[:length],
                summary=previous,
            )
            size = await measure(chunk)
            if size + 256 <= limit:
                break
            length = int(length * (limit - 288) / size)
            if length < 1:
                raise Blocked("context_full")
        try:
            previous = await summarize(chunk)
        except Blocked as error:
            # No unsealed summary can replace history. Never mask an unknown
            # request, expired lease or binding failure as a size error.
            if (
                error.code == "summary_failed"
                and await measure(prompt) + reserve > limit
            ):
                raise Blocked("context_full") from None
            raise
        step += 1
        request += 1
        source = source[length:].lstrip()
    reduced = prompt.model_copy(
        update={
            "step_no": step,
            "request_no": request,
            "summary": previous,
            "history": prompt.history[cut:],
        }
    )
    if await measure(reduced) + reserve > limit:
        raise Blocked("context_full")
    return reduced, cut

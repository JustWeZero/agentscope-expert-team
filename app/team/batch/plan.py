"""Validate an entire delegation graph before creating any task or delivery."""

from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter

from app.checkpoints.payload import encode
from app.identity import Rejected
from app.results.selection import Pick, scalar
from app.team import policy
from contracts.agents import ResourceRef, TeamStep

from .contract import Batch, Index

REPORT_CONDITIONS = "\n\n请返回 JSON 对象，在顶层 conditions 对象中如实报告实际采用的共同条件，不明时填 null。"
ACTIVE = {"ready", "running", "waiting"}


@dataclass(frozen=True)
class Prior:
    task_id: int
    attempt: int
    key: str
    state: str
    candidate: ResourceRef
    read_only: bool
    available: bool
    writes: frozenset[str] = frozenset()
    replaced: bool = False


@dataclass
class Assignment:
    permission: TeamStep
    target: tuple[int, int]
    instruction: str
    inputs: dict
    writes: frozenset[str]
    # Negative keys reference new steps by proposal order until database IDs exist.
    prerequisites: dict[int, str] = field(default_factory=dict)
    replaces: int | None = None
    reason: str | None = None
    sources: dict[str, tuple[Pick, int]] = field(default_factory=dict)


def existing(ref, prior: dict[int, Prior]):
    value = prior.get(int(ref.task_id))
    if (
        value is None
        or not value.available
        or value.replaced
        or value.attempt != ref.attempt_no
    ):
        raise Rejected(
            409, "stale_predecessor", "前置任务不在当前目标修订内，或尝试和授权已失效。"
        )
    return value


def _instruction(step, inputs, common_conditions):
    if any(
        isinstance(v, str) and (not v.strip() or "\x00" in v) for v in inputs.values()
    ):
        raise Rejected(422, "invalid_input", "步骤输入不能为空。")
    value = step.instruction
    if common_conditions:
        value += REPORT_CONDITIONS
    if inputs:
        try:
            payload = encode(inputs)
        except (ValueError, UnicodeError):
            raise Rejected(422, "invalid_input", "步骤输入不是有效的 JSON。") from None
        if len(payload) > 32000:
            raise Rejected(
                422, "input_too_large", "步骤输入编码后不能超过 32000 字节。"
            )
        value += "\n\n步骤输入\n" + payload.decode()
    if len(value) > 32000:
        raise Rejected(422, "invalid_input", "步骤指令和输入合计超过 32000 字。")
    return value


def _links(step, count, prior):
    links = {}
    for kind, refs in (
        ("start_after", step.start_after),
        ("submit_after", step.submit_after),
    ):
        for ref in refs:
            if isinstance(ref, Index):
                if ref.index > count:
                    raise Rejected(409, "unknown_step", "批内依赖序号超出范围。")
                links[-ref.index] = kind
            else:
                item = existing(ref, prior)
                if item.state not in ACTIVE | {"done"}:
                    raise Rejected(
                        409,
                        "failed_predecessor",
                        "失败或已取消的任务不能作为前置成果。",
                    )
                links[item.task_id] = kind
    return links


def _conflicts(plan, prior):
    graph = {-i: set(item.prerequisites) for i, item in enumerate(plan, 1)}
    writes = {
        tid: old.writes
        for tid, old in prior.items()
        if old.state in ACTIVE and old.writes
    }
    try:
        sequence = tuple(TopologicalSorter(graph).static_order())
    except CycleError:
        raise Rejected(409, "dependency_cycle", "派工步骤不能循环依赖。") from None
    ancestors = {}
    for node in sequence:
        if node > 0:
            ancestors[node] = set()
            continue
        before = graph[node].copy()
        for previous in graph[node]:
            before.update(ancestors[previous])
        ancestors[node] = before
        objects = plan[-node - 1].writes
        if not objects:
            continue
        if any(
            other not in before and current & objects
            for other, current in writes.items()
        ):
            raise Rejected(
                409, "write_conflict", "多个并行步骤会修改同一对象，请明确先后顺序。"
            )
        writes[node] = objects


def resolve_steps(
    batch: Batch,
    authority,
    prior: dict[int, Prior],
    *,
    read_only=False,
    delivered=None,
    recomputing=frozenset(),
    inherited=frozenset(),
):
    """Policy prerequisites become start barriers, never claims of a completed result."""
    content, options, targets = authority
    steps = [batch, *batch.additional_steps]
    order = {item.key: -n for n, item in enumerate(steps, 1)}
    if inherited.intersection(order):
        raise Rejected(409, "duplicate_step", "已选用的原目标成果不能重复派工。")
    if len(steps) != len(order):
        raise Rejected(409, "duplicate_step", "同批的步骤名称不能重复。")
    by_key = {v.key: v for v in prior.values() if not v.replaced}
    definitions = {s.key: s for s in content.team.steps} if content.team else {}
    assignments = []
    for step in steps:
        links = _links(step, len(steps), prior)
        inputs = step.inputs.copy()
        sources = {}
        for name, pick in step.inputs.items():
            if not isinstance(pick, Pick):
                continue
            if not step.reason:
                raise Rejected(422, "reason_required", "请说明引用成果调整分工的原因。")
            upstream = existing(pick, prior)
            result = (delivered or {}).get((upstream.task_id, upstream.attempt))
            if not result or upstream.state != "done":
                raise Rejected(403, "source_unavailable", "成果尚未投递或已失效。")
            inputs[name] = scalar(result.document, pick)
            sources[name] = (pick, result.artifact_id)
            links[upstream.task_id] = "start_after"
        previous = by_key.get(step.key)
        replacement = None
        if step.replaces:
            tid = int(step.replaces.task_id)
            if tid in recomputing:
                # A superseded input can already have hidden the old output.
                old = prior[tid]
                valid = (
                    old.state == "done"
                    and old.attempt == step.replaces.attempt_no
                    and old.candidate == step.candidate
                    and not old.replaced
                )
            else:
                old = existing(step.replaces, prior)
                valid = old.state == "failed" and old.read_only
            if not valid or old.writes or old.key != step.key or previous != old:
                raise Rejected(
                    409, "invalid_replacement", "只能显式替代同一步骤的一次只读失败。"
                )
            replacement = old.task_id
        elif previous is not None:
            raise Rejected(409, "duplicate_step", "该目标修订已包含此步骤。")
        required = set()
        if step.key in definitions:
            for key in definitions[step.key].depends_on:
                if key in inherited:
                    required.add(key)
                    continue
                if key in order:
                    links[order[key]] = "start_after"
                else:
                    upstream = by_key.get(key)
                    if (
                        not upstream
                        or not upstream.available
                        or upstream.state not in ACTIVE | {"done"}
                    ):
                        raise Rejected(
                            409, "prerequisite_missing", "缺少已授权的前置步骤。"
                        )
                    links[upstream.task_id] = "start_after"
                required.add(key)
        permission = policy.authorize(
            content, options, step.key, step.candidate, required, inputs
        )
        target = targets.get(step.candidate)
        if target is None or target[1] != step.candidate.version:
            raise Rejected(409, "candidate_unavailable", "所选候选未登记或版本已变化。")
        if replacement is not None:
            permission = permission.model_copy(update={"read_only": True})
        if step.writes and (permission.read_only or read_only):
            raise Rejected(403, "write_forbidden", "只读步骤不能声明写入。")
        instruction = _instruction(step, inputs, content.team.common_conditions)
        if any(o.ref == step.candidate and o.kind == "external" for o in options.candidates):
            instruction = step.instruction
        assignments.append(
            Assignment(
                permission,
                target,
                instruction,
                inputs,
                frozenset(step.writes),
                links,
                replacement,
                step.reason,
                sources,
            )
        )
    _conflicts(assignments, prior)
    return assignments

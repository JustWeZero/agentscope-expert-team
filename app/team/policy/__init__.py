"""Apply the supervisor's published contract to current grants and delivered evidence."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite

from app.identity import Rejected
from contracts.agents import (
    AgentContent,
    AgentOptions,
    ResourceRef,
    TeamBudget,
    TeamStep,
)


def _check_candidate(step: TeamStep, options: AgentOptions):
    option = next((o for o in options.candidates if o.ref == step.candidate), None)
    if option is None:
        raise Rejected(409, "candidate_unavailable", "候选版本已停用或不再授权。")
    if not set(step.allowed_tools or ()).issubset(option.tool_names):
        raise Rejected(409, "tool_unavailable", "步骤请求的工具超出该候选版本的权限。")


def validate_release(content: AgentContent, options: AgentOptions):
    if content.team:
        for step in content.team.steps:
            _check_candidate(step, options)


def unavailable_steps(content: AgentContent, options: AgentOptions) -> list[str]:
    gaps = []
    if content.team:
        for step in content.team.steps:
            try:
                _check_candidate(step, options)
            except Rejected as exc:
                gaps.append(f"{step.key} {exc}")
    return gaps


def _known(value):
    if isinstance(value, str):
        return bool(value.strip())
    return type(value) in (bool, int) or type(value) is float and isfinite(value)


def authorize(
    content: AgentContent,
    options: AgentOptions,
    key: str,
    candidate: ResourceRef,
    completed: set[str],
    inputs: Mapping,
    budget: TeamBudget | None = None,
) -> TeamStep:
    """Called inside the root lock with fresh options and server-verified predecessors."""
    team = content.team
    if not team or team.mode != "autonomous":
        raise Rejected(409, "summary_only", "只读汇总不能委派。")
    if candidate.version is None or candidate not in content.candidates:
        raise Rejected(409, "outside_team", "只能委派给发布时选定的候选版本。")
    if budget and any(
        value > getattr(team.budget, name)
        for name, value in budget.model_dump().items()
    ):
        raise Rejected(409, "budget_exceeded", "提议超出已发布的团队预算。")
    step = next((s for s in team.steps if s.key == key), None)
    if not team.steps:
        step = TeamStep(key=key, candidate=candidate, required=False)
    if not step or step.candidate != candidate:
        raise Rejected(409, "step_mismatch", "步骤或候选与发布的分工不符。")
    _check_candidate(step, options)
    if not completed.issuperset(step.depends_on):
        raise Rejected(409, "prerequisite_missing", "步骤的必需前置成果尚未交付。")
    if any(
        not _known(inputs.get(k)) for k in team.common_conditions + step.input_fields
    ):
        raise Rejected(409, "input_missing", "请先补全共同条件和步骤输入。")
    return step


@dataclass(frozen=True)
class Evidence:
    """The caller resolves inputs, results and exact file versions from private storage."""

    candidate: ResourceRef
    inputs: Mapping
    outputs: Mapping
    files: Mapping[str, str] = field(default_factory=dict)


def assess(
    content: AgentContent, options: AgentOptions, delivered: Mapping[str, Evidence]
) -> list[str]:
    team = content.team
    if not team or team.mode != "autonomous":
        return []
    if not team.steps:
        errors = []
        for key, fact in delivered.items():
            try:
                authorize(content, options, key, fact.candidate, set(), fact.inputs)
            except Rejected as exc:
                errors.append(f"{key} {exc}")
        if errors:
            return errors
        team = team.model_copy(
            update={
                "steps": [
                    TeamStep(key=k, candidate=f.candidate) for k, f in delivered.items()
                ]
            }
        )
    by_key = {s.key: s for s in team.steps}
    needed = {s.key for s in team.steps if s.required or s.key in delivered}
    pending = list(needed)
    while pending:
        for predecessor in by_key[pending.pop()].depends_on:
            if predecessor not in needed:
                needed.add(predecessor)
                pending.append(predecessor)
    gaps = [
        f"{k} 未列入已发布分工" for k in delivered if team.steps and k not in by_key
    ]
    common = {}
    for step in team.steps:
        if step.key not in needed:
            continue
        try:
            _check_candidate(step, options)
        except Rejected as exc:
            gaps.append(f"{step.key} {exc}")
            continue
        fact = delivered.get(step.key)
        if not fact or fact.candidate != step.candidate:
            gaps.append(f"{step.key} 缺少指定候选版本的成果")
            continue
        for name in team.common_conditions:
            value = fact.inputs.get(name)
            if not _known(value):
                gaps.append(f"{step.key} 缺少共同条件「{name}」")
                continue
            actual = (type(value), value)
            if common.setdefault(name, actual) != actual:
                gaps.append(f"{step.key} 的共同条件「{name}」不一致")
        for label, fields, values in (
            ("输入", step.input_fields, fact.inputs),
            ("输出", step.output_fields, fact.outputs),
        ):
            for name in fields:
                if not _known(values.get(name)):
                    gaps.append(f"{step.key} 缺少{label}「{name}」")
        for rule in step.required_files:
            text = fact.files.get(rule.name)
            if not text or not text.strip():
                gaps.append(f"{step.key} 缺少有效文件「{rule.name}」")
            elif any(part not in text for part in rule.must_contain):
                gaps.append(f"{step.key} 的文件「{rule.name}」缺少必需内容")
    return gaps

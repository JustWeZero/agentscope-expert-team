"""Assess one pinned revision. The caller holds the goal lock when applying changes."""

from collections import defaultdict
from dataclasses import dataclass

from app.identity import Rejected
from app.team.policy import _known
from contracts.models.chat import parse_json


def adopted(inputs, outputs, common_conditions):
    actual = dict(inputs)
    reported = outputs.get("conditions") if isinstance(outputs, dict) else None
    for name in common_conditions:
        value = reported.get(name) if isinstance(reported, dict) else None
        actual[name] = value if _known(value) else None
    return actual


def _actual(state, common, inputs, answer):
    if state != "done" or inputs is None or not common:
        return inputs
    try:
        outputs = parse_json(answer) if answer else {}
    except (ValueError, RecursionError):
        outputs = {}
    return adopted(inputs, outputs, common)


@dataclass(frozen=True)
class Impact:
    affected: frozenset[int]
    clarify: frozenset[int]
    reusable: frozenset[int]
    writes: frozenset[int]
    attempts: dict[int, int]
    reasons: dict[int, str]
    conditions: dict[int, dict]


def assess(db, sid, root_id, revision_no, *, conditions=None, invalidated=()):
    key = (sid, root_id, revision_no)
    rows = db.execute(
        """SELECT task_id,attempt_no,state,common_conditions,inputs,has_writes,answer
           FROM replan_branches WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)""",
        key,
    ).fetchall()
    branches = [
        (tid, attempt, state, common, _actual(state, common, inputs, answer), writes)
        for tid, attempt, state, common, inputs, writes, answer in rows
    ]
    if not branches:
        raise Rejected(409, "stale_revision", "找不到可调整的当前分工。")
    attempts = {tid: attempt for tid, attempt, *_ in branches}
    affected = {}
    clarify = {}
    values = defaultdict(set)
    completed = set()
    writes = set()
    for tid, attempt in invalidated:
        if attempts.get(tid) != attempt:
            raise Rejected(409, "stale_predecessor", "要调整的分支或尝试已经变化。")
        affected[tid] = "evidence_withdrawn"
    for tid, _, state, common, inputs, wrote in branches:
        if wrote:
            writes.add(tid)
        if inputs is None:
            affected[tid] = "source_unavailable"
        elif state in ("failed", "cancelled"):
            affected[tid] = state
        elif state == "done":
            completed.add(tid)
        if tid not in affected:
            for name in common or ():
                value = inputs.get(name)
                if _known(value):
                    values[name].add((type(value), value))
    changes = conditions or {}
    known_names = {name for _, _, _, names, _, _ in branches for name in names or ()}
    if changes.keys() - known_names:
        raise Rejected(422, "unknown_condition", "只能按已发布的共同条件对齐分支。")
    for tid, _, _, common, inputs, _ in branches:
        if tid in affected:
            continue
        for name in common or ():
            actual = inputs.get(name)
            if not _known(actual) or name in changes and not _known(changes[name]):
                clarify[tid] = "condition_unknown"
            elif name in changes:
                expected = changes[name]
                if type(actual) is not type(expected) or actual != expected:
                    affected[tid] = "condition_changed"
            elif len(values[name]) > 1:
                clarify[tid] = "condition_conflict"

    successors = defaultdict(list)
    for src, n, target in db.execute(
        """SELECT source_id,source_attempt,target_id FROM replan_links
           WHERE (scope_id,root_id,revision_no)=(%s,%s,%s)""",
        key,
    ):
        if target not in attempts:
            continue
        if attempts.get(src) != n:
            affected[target] = "stale_predecessor"
        successors[src].append(target)
    for group in (affected, clarify):
        todo = list(group)
        while todo:
            for child in successors[todo.pop()]:
                if child not in group:
                    group[child] = "dependency"
                    todo.append(child)
    return Impact(
        frozenset(affected),
        frozenset(clarify.keys() - affected.keys()),
        frozenset(completed - affected.keys() - clarify.keys()),
        frozenset(writes),
        attempts,
        clarify | affected,
        {
            tid: {k: inputs.get(k) for k in (names or ())}
            for tid, _, state, names, inputs, _ in branches
            if state == "done" and inputs is not None
        },
    )

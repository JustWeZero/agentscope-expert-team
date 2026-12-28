"""Rebuild only affected read-only work from sealed inputs, under the parent lease."""

from collections import defaultdict
from pydantic import ValidationError

from app.identity import Rejected
from app.team import batch, replan
from app.team.batch.plan import REPORT_CONDITIONS
from app.team.policy import _known
from contracts.tasks import Attempt, Message, Wire


class Request(Wire):
    basis: Attempt
    reason: Message


def reject():
    raise Rejected(
        409,
        "recompute_unavailable",
        "请核对当前已完成的依据、待澄清的条件和依赖。不得重放写入。",
    )


def plan(turn, request, receipts):
    sid, parent, _ = turn.key
    key = sid, int(turn.msg.root_id), turn.msg.revision_no
    db = turn.db
    basis = int(request.basis.task_id)
    seen = {
        (int(tid), n)
        for _, _, tid, n, state, text, _ in receipts
        if state == "done" and text
    }
    if (basis, request.basis.attempt_no) not in seen:
        reject()
    current = replan.assess(db, *key)
    conditions = current.conditions.get(basis)
    if (
        not conditions
        or not all(map(_known, conditions.values()))
        or current.attempts[basis] != request.basis.attempt_no
    ):
        reject()
    impact = replan.assess(db, *key, conditions=conditions)
    if basis not in impact.reusable or not impact.affected:
        reject()

    originals = {}
    newer = {}
    for tid, name, candidate, instruction, inputs, old, state in db.execute(
        """SELECT s.task_id,d.step_key,d.candidate,d.instruction,s.inputs,s.replaces,t.state
           FROM delegation_step s JOIN delegated_tools d ON (d.scope_id,d.target_id)=(s.scope_id,s.task_id)
           JOIN task t ON (t.scope_id,t.task_id)=(s.scope_id,s.task_id)
           WHERE (s.scope_id,s.root_id,s.revision_no,d.source_id)=(%s,%s,%s,%s) ORDER BY s.task_id""",
        (*key, parent),
    ):
        if old:
            newer[old] = tid
        if tid in impact.affected and state == "done" and tid not in impact.writes:
            originals[tid] = (name, candidate, instruction, inputs)

    def latest(tid):
        while tid in newer:
            tid = newer[tid]
        return tid

    links = defaultdict(dict)
    picks = defaultdict(list)
    for src, target, phase in db.execute(
        "SELECT source_id,target_id,phase FROM task_barrier WHERE scope_id=%s AND target_id=ANY(%s)",
        (sid, list(originals)),
    ):
        links[target][latest(src)] = phase
    for target, field, source, pointer in db.execute(
        "SELECT target_id,field_name,source_id,pointer FROM selected_input WHERE scope_id=%s AND target_id=ANY(%s)",
        (sid, list(originals)),
    ):
        picks[target].append((field, latest(source), pointer))

    # A selected scalar must be read from a completed new version in a later round.
    eligible = {
        tid
        for tid in originals
        if all(source in impact.reusable for _, source, _ in picks[tid])
    }
    while True:
        blocked = {
            tid for tid in eligible if links[tid].keys() - eligible - impact.reusable
        }
        if not blocked:
            break
        eligible -= blocked
    if not eligible or len(eligible) > 32:
        reject()
    order = {tid: i for i, tid in enumerate(sorted(eligible), 1)}
    steps = []
    types = {str: "string", int: "integer", float: "number", bool: "boolean"}
    for tid in order:
        name, candidate, instruction, inputs = originals[tid]
        args = inputs | conditions
        for field, source, pointer in picks[tid]:
            if field in conditions:
                reject()
            args[field] = dict(
                task_id=str(source),
                attempt_no=impact.attempts[source],
                pointer=pointer,
                type=types[type(inputs[field])],
            )
        barriers = {"start_after": [], "submit_after": []}
        for src, phase in links[tid].items():
            barriers[phase].append(
                dict(index=order[src])
                if src in order
                else dict(task_id=str(src), attempt_no=impact.attempts[src])
            )
        # Drop only the platform's final serialized input, never text inside the prompt.
        task, marker, _ = (instruction or "").rpartition(
            REPORT_CONDITIONS + "\n\n步骤输入\n"
        )
        if not marker:
            reject()
        note = "\n依据最新步骤输入重新核对，取代原指令中不一致的条件。"
        steps.append(
            dict(
                key=name,
                candidate=candidate,
                instruction=task.removesuffix(note) + note,
                inputs=args,
                reason=request.reason,
                replaces=dict(task_id=str(tid), attempt_no=impact.attempts[tid]),
                **barriers,
            )
        )
    try:
        proposal = batch.Proposal.model_validate(
            dict(**steps[0], additional_steps=steps[1:])
        )
    except ValidationError:
        reject()
    return proposal, eligible, sorted(impact.affected)

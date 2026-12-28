"""A checkpoint, an accepted batch and its input cursor share one lease transaction."""

from pydantic import ValidationError

from app.identity import Rejected
from app.team import batch, budget, recompute
from app.team.policy import Evidence
from app.team import delivery
from app.team.replan import adopted
from contracts.models.chat import parse_json

from . import _receipts, resolve


def _action(text):
    if not text.lstrip().startswith("{"):
        return "deliver", None
    try:
        raw = parse_json(text)
    except (ValueError, RecursionError):
        return "revise", "请检查 JSON 的括号，additional_steps 必须放在最外层对象内部。"
    if not isinstance(raw, dict) or "action" not in raw:
        return "deliver", None
    action = raw.pop("action")
    if action in ("delegate", "recompute"):
        try:
            schema = batch.Proposal if action == "delegate" else recompute.Request
            return action, schema.model_validate(raw)
        except ValidationError as exc:
            error = exc.errors(include_input=False, include_url=False)[0]
            path = ".".join(map(str, error["loc"]))[:120]
            return (
                "revise",
                f"派工字段 {path} 不符合格式（{error['type']}），请按示例修正。",
            )
    if action in ("wait", "partial") and not raw:
        return action, None
    return "revise", None


def _dispatch(turn, request_id, proposal, recomputing=frozenset()):
    msg = turn.msg
    body = batch.Batch(
        action_id=str(request_id),
        revision_no=msg.revision_no,
        attempt_no=msg.attempt_no,
        stop_epoch=msg.stop_epoch,
        **proposal.model_dump(),
    )
    with turn.db.transaction():
        return batch.accept(
            turn.db,
            turn.key[0],
            int(msg.root_id),
            turn.key[1],
            body,
            resolve,
            recomputing=recomputing,
        )


def _evidence(turn, receipts, common_conditions):
    from contracts.agents import ResourceRef

    delivered = {}
    for _, key, tid, attempt, state, text, candidate in receipts:
        if state != "done" or not text:
            continue
        try:
            outputs = parse_json(text)
        except (ValueError, RecursionError):
            outputs = {}
        row = turn.db.execute(
            """SELECT inputs FROM delegation_step s JOIN task t USING(scope_id,task_id,root_id,revision_no)
               WHERE (s.scope_id,s.task_id,t.attempt_no,t.state)=(%s,%s,%s,'done')
                 AND NOT EXISTS(SELECT FROM delegation_step n WHERE
                   (n.scope_id,n.replaces,n.replaced_attempt)=(t.scope_id,t.task_id,t.attempt_no))""",
            (turn.key[0], int(tid), attempt),
        ).fetchone()
        if not row:
            continue
        delivered[key] = Evidence(
            ResourceRef.model_validate(candidate),
            adopted(row[0], outputs, common_conditions),
            outputs if isinstance(outputs, dict) else {},
        )
    return delivered


def _pause(turn, immediate):
    updated = turn.db.execute(
        """UPDATE task SET state='waiting',holder=NULL,due=NULL,claimed_at=NULL
           WHERE (scope_id,task_id,attempt_no,lease_epoch)=(%s,%s,%s,%s)
             AND state='running' AND due>clock_timestamp()""",
        (*turn.key, turn.epoch),
    ).rowcount
    if updated != 1:
        raise PermissionError
    budget.pause_dependency(turn.db, *turn.key[:2])
    if immediate:
        turn.db.execute(
            "UPDATE task SET state='ready' WHERE (scope_id,task_id,attempt_no)=(%s,%s,%s)",
            turn.key,
        )


def commit(turn, request_id, answer):
    round_ = turn.decision
    sid, tid, attempt = turn.key
    root, revision = int(turn.msg.root_id), turn.msg.revision_no
    doc, options, versions = resolve(turn.db, sid, root, tid, revision)
    receipts = _receipts(turn)
    pending = turn.db.execute(
        """SELECT EXISTS (SELECT FROM delegated_tools d JOIN task t
             ON (t.scope_id,t.task_id)=(d.scope_id,d.target_id)
           WHERE (d.scope_id,d.source_id)=(%s,%s) AND t.state IN ('ready','running','waiting'))""",
        (sid, tid),
    ).fetchone()[0]
    action, proposal = _action(answer)
    audit = (None, None, None)
    feedback = None
    meaningful = False
    immediate = False
    review = None
    if set(versions) != set(doc.candidates):
        raise Rejected(409, "candidate_unavailable", "候选授权已失效。")
    if receipts and receipts[-1][0] > round_.through:
        action, feedback, immediate, meaningful = (
            "revise",
            "决策期间收到新成果，请根据最新回执重新判断。",
            True,
            True,
        )
    elif action == "recompute":
        try:
            if pending:
                recompute.reject()
            revised, eligible, affected = recompute.plan(turn, proposal, receipts)
            _dispatch(turn, request_id, revised, eligible)
            meaningful = True
            audit = (int(proposal.basis.task_id), proposal.basis.attempt_no, affected)
        except Rejected as error:
            action, feedback, immediate = "revise", str(error), True
    elif action == "delegate":
        try:
            _dispatch(turn, request_id, proposal)
            meaningful = True
        except Rejected as error:
            action, feedback, immediate = "revise", str(error), True
    elif action in ("wait", "deliver", "partial") and pending:
        action, meaningful = "wait", True
    elif action in ("deliver", "partial"):
        evidence = _evidence(turn, receipts, doc.team.common_conditions)
        inherited_refs = []
        if turn.db.execute(
            "SELECT 1 FROM goal_origin WHERE (scope_id,root_id)=(%s,%s)", (sid, root)
        ).fetchone():
            from app.team.delivery.inherited import inherited, sources

            evidence.update(inherited(turn, doc.team.common_conditions))
            inherited_refs = sources(turn)
        review = delivery.review(turn, doc, options, receipts, evidence, inherited_refs)
        if review.gaps and action == "deliver":
            feedback = "；".join(g["reason"] for g in review.gaps)[:2000]
            action, immediate = "revise", True
        elif action == "partial" and not review.gaps:
            action, feedback, immediate = (
                "revise",
                "当前没有缺项，请给出完整答复。",
                True,
            )
        else:
            meaningful = True
            action = "deliver"
            turn.delivery = review
    else:
        feedback = proposal or "当前没有可等待的步骤，请给出合法分工或最终答复。"
        action, immediate = "revise", True
    quota = budget.record_decision(
        turn.db, sid, root, revision, round_.number, meaningful=meaningful
    )
    if quota["exhausted"]:
        if review and review.gaps:
            turn.delivery = review
            action = "deliver"
        else:
            action = "stop"
    turn.db.execute(
        """INSERT INTO supervisor_decision(scope_id,task_id,attempt_no,step_no,decision_no,
                                          request_id,through_id,action,feedback,basis_id,basis_attempt,affected)
           SELECT scope_id,task_id,attempt_no,step_no,%s,request_id,%s,%s,%s,%s,%s,%s FROM model_call
           WHERE (scope_id,task_id,attempt_no,request_id)=(%s,%s,%s,%s)""",
        (
            round_.number,
            round_.through,
            action,
            feedback,
            *audit,
            *turn.key,
            request_id,
        ),
    )
    if action not in ("stop", "deliver"):
        _pause(turn, immediate)
        return "waiting"
    return action

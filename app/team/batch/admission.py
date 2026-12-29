"""Admit one entire parent decision under the goal lock and trusted authority."""

import json
from hashlib import sha256

from psycopg.types.json import Jsonb

from app.identity import Rejected
from app.results.selection import delivered
from app.tasks import edges
from app.team.permissions import freeze
from contracts.agents import ResourceRef

from .contract import Batch
from .plan import Prior, resolve_steps


def _parent(db, sid, root, parent, proposal):
    row = db.execute(
        """SELECT r.conversation_id,p.read_only,sp.autonomous FROM task t
        JOIN root_task r USING(scope_id,root_id,revision_no,stop_epoch)
        JOIN conversation c USING(scope_id,conversation_id)
        LEFT JOIN supervisor_plan sp ON (sp.scope_id,sp.task_id)=(t.scope_id,t.task_id)
        JOIN task_tool_policy p ON (p.scope_id,p.task_id)=(t.scope_id,t.task_id)
        WHERE (t.scope_id,t.root_id,t.task_id,t.revision_no,t.attempt_no,t.stop_epoch)=(%s,%s,%s,%s,%s,%s)
          AND (c.trial_id IS NULL OR EXISTS (
              SELECT FROM agent_trial_receipt a JOIN agent_trial_plan plan USING(scope_id,plan_id)
              WHERE (a.scope_id,a.root_id,a.trial_id)=(r.scope_id,r.root_id,c.trial_id)
                AND plan.expires_at>clock_timestamp()))
          AND p.admitted AND r.state='active' AND t.state='running'
          AND t.due>clock_timestamp() FOR UPDATE OF t,r""",
        (
            sid,
            root,
            parent,
            proposal.revision_no,
            proposal.attempt_no,
            int(proposal.stop_epoch),
        ),
    ).fetchone()
    if not row:
        raise Rejected(409, "stale_action", "派工来源已变化或尝试已结束。")
    if not row[2]:
        raise Rejected(403, "delegate_denied", "只有自主调度的主管可以向直属专家委派任务。")
    return row[:2]


def _prior(db, sid, root, rev):
    rows = db.execute(
        """SELECT t.task_id,t.attempt_no,d.step_key,t.state,d.candidate,d.read_only,
           p.available AND (t.state<>'done' OR EXISTS(
                SELECT FROM event e JOIN expert_output o USING(scope_id,task_id,attempt_no,event_id)
                 WHERE (e.scope_id,e.task_id,e.attempt_no)=(t.scope_id,t.task_id,t.attempt_no)
                   AND e.kind='task.done' AND o.body IS NOT NULL AND o.final_request_id IS NOT NULL)),
           s.writes,EXISTS(SELECT FROM delegation_step n WHERE
              (n.scope_id,n.replaces,n.replaced_attempt)=(t.scope_id,t.task_id,t.attempt_no))
        FROM delegation_step s JOIN task t USING(scope_id,root_id,revision_no,task_id)
        JOIN delegated_tools d ON (d.scope_id,d.target_id)=(t.scope_id,t.task_id)
        LEFT JOIN preset_release p ON (p.scope_id,p.resource_id,p.version)=(t.scope_id,t.resource_id,t.version)
        WHERE (s.scope_id,s.root_id,s.revision_no)=(%s,%s,%s) ORDER BY t.task_id""",
        (sid, root, rev),
    )
    return {
        tid: Prior(
            tid,
            attempt,
            key,
            state,
            ResourceRef.model_validate(ref),
            ro,
            bool(ok),
            frozenset(writes),
            replaced,
        )
        for tid, attempt, key, state, ref, ro, ok, writes, replaced in rows
    }


def _instantiate(db, index, parent, cid, epoch, position, step, prior):
    sid, root, rev, _ = index
    if not db.execute(
        """SELECT 1 FROM preset_release p JOIN resource_version v USING(scope_id,resource_id,version)
           WHERE (p.scope_id,p.resource_id,p.version)=(%s,%s,%s) AND p.available AND v.revoked_at IS NULL
           FOR SHARE OF v""",
        (sid, *step.target),
    ).fetchone():
        raise Rejected(409, "candidate_unavailable", "候选版本或所需的连接已不可用。")
    tid = db.execute(
        """INSERT INTO task(scope_id,root_id,revision_no,stop_epoch,resource_id,version)
                      VALUES (%s,%s,%s,%s,%s,%s) RETURNING task_id""",
        (sid, root, rev, epoch, *step.target),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO attempt(scope_id,task_id,attempt_no) VALUES (%s,%s,1)", (sid, tid)
    )
    db.execute(
        """INSERT INTO task_edge(scope_id,root_id,revision_no,source_id,target_id,kind)
                VALUES (%s,%s,%s,%s,%s,'delegate')""",
        (sid, root, rev, parent, tid),
    )
    db.execute(
        """WITH created AS (
           INSERT INTO chat_instance(scope_id,conversation_id,resource_id,version)
           VALUES (%s,%s,%s,%s) RETURNING scope_id,instance_id)
           INSERT INTO task_instance(scope_id,task_id,instance_id)
           SELECT scope_id,%s,instance_id FROM created""",
        (sid, cid, *step.target, tid),
    )
    freeze(db, sid, tid, step.permission, instruction=step.instruction)
    db.execute(
        """INSERT INTO delegation_step(scope_id,root_id,revision_no,action_id,position,task_id,
              inputs,writes,replaces,replaced_attempt,reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            *index,
            position,
            tid,
            Jsonb(step.inputs),
            sorted(step.writes),
            step.replaces,
            prior[step.replaces].attempt if step.replaces else None,
            step.reason,
        ),
    )
    return tid


def _emit(db, sid, root, rev, epoch, prior, ids, tid, step):
    for ref, phase in step.prerequisites.items():
        upstream, attempt = (ids[-ref - 1], 1) if ref < 0 else (ref, prior[ref].attempt)
        db.execute(
            """INSERT INTO task_edge(scope_id,root_id,revision_no,source_id,target_id,kind)
                    VALUES (%s,%s,%s,%s,%s,'depends')""",
            (sid, root, rev, upstream, tid),
        )
        db.execute(
            """INSERT INTO task_barrier(scope_id,source_id,source_attempt,target_id,target_attempt,phase)
                  VALUES (%s,%s,%s,%s,1,%s)""",
            (sid, upstream, attempt, tid, phase),
        )
    if step.sources:
        with db.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO selected_input(scope_id,target_id,field_name,source_id,source_attempt,artifact_id,pointer)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                [
                    (
                        sid,
                        tid,
                        name,
                        int(pick.task_id),
                        pick.attempt_no,
                        artifact,
                        pick.pointer,
                    )
                    for name, (pick, artifact) in step.sources.items()
                ],
            )
    key = (sid, tid, 1)
    ready = edges.status(db, key, "start_after")
    if ready == "blocked" or edges.status(db, key) == "blocked":
        raise Rejected(409, "stale_predecessor", "前置成果不再可用。")
    eid = db.execute(
        """INSERT INTO event(scope_id,task_id,attempt_no,kind) VALUES (%s,%s,%s,'task.submitted')
        RETURNING event_id""",
        key,
    ).fetchone()[0]
    if ready == "waiting":
        edges.park(db, key, "start_after")
        return
    db.execute(
        """INSERT INTO outbox(scope_id,task_id,attempt_no,event_id,action,action_version)
               VALUES (%s,%s,%s,%s,'dispatch',%s)""",
        (*key, eid, f"v1:{rev}:{epoch}"),
    )


def accept(
    db,
    sid: int,
    root_id: int,
    parent_task_id: int,
    proposal: Batch,
    resolve,
    *,
    recomputing=frozenset(),
):
    """Called by the platform while the issuing parent still owns its lease."""
    from app.team.budget import validate_delegations
    from app.team.delivery.inherited import prerequisites

    index = sid, root_id, proposal.revision_no, proposal.action_id
    digest = sha256(
        json.dumps(
            proposal.model_dump(mode="json"), sort_keys=True, ensure_ascii=False
        ).encode()
    ).digest()
    with db.transaction():
        cid, read_only = _parent(db, sid, root_id, parent_task_id, proposal)
        receipt = db.execute(
            """SELECT parent_id,request_hash FROM delegation_batch
            WHERE (scope_id,root_id,revision_no,action_id)=(%s,%s,%s,%s)""",
            index,
        ).fetchone()
        if receipt:
            if receipt != (parent_task_id, digest):
                raise Rejected(409, "action_conflict", "派工动作已关联另一批内容。")
            rows = db.execute(
                """SELECT task_id FROM delegation_step
                WHERE (scope_id,root_id,revision_no,action_id)=(%s,%s,%s,%s) ORDER BY position""",
                index,
            )
            return {"task_ids": [str(r[0]) for r in rows]}
        authority = resolve(db, sid, root_id, parent_task_id, proposal.revision_no)
        inherited = prerequisites(db, sid, root_id, authority)
        prior = _prior(db, sid, root_id, proposal.revision_no)
        results = delivered(
            db,
            sid,
            root_id,
            proposal.revision_no,
            parent_task_id,
            [proposal, *proposal.additional_steps],
        )
        steps = resolve_steps(
            proposal,
            authority,
            prior,
            read_only=read_only,
            delivered=results,
            recomputing=recomputing,
            inherited=inherited,
        )
        validate_delegations(
            db,
            sid,
            root_id,
            proposal.revision_no,
            [(parent_task_id, *s.target) for s in steps],
        )
        db.execute(
            """INSERT INTO delegation_batch(scope_id,root_id,revision_no,action_id,
                    parent_id,parent_attempt,request_hash) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (*index, parent_task_id, proposal.attempt_no, digest),
        )
        epoch = int(proposal.stop_epoch)
        ids = [
            _instantiate(db, index, parent_task_id, cid, epoch, n, step, prior)
            for n, step in enumerate(steps, 1)
        ]
        for tid, step in zip(ids, steps, strict=True):
            _emit(db, sid, root_id, proposal.revision_no, epoch, prior, ids, tid, step)
        db.execute("SELECT pg_notify('aet_queue','')")
        return {"task_ids": list(map(str, ids))}

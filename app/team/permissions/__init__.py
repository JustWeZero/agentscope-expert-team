"""Restrictions are attached by trusted submit and dispatch code, never by the model."""

from dataclasses import dataclass

from psycopg.types.json import Jsonb

from app.identity import Rejected
from app.storage import Scope
from contracts.agents import TeamStep


def restrict(db, sid: int, root_id: int) -> None:
    db.execute(
        "INSERT INTO read_only_goal(scope_id,root_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
        (sid, root_id),
    )


@dataclass(frozen=True)
class _Target:
    resource_id: int
    version: int


def _available(db, scope, target):
    from app.tools import capabilities, discovery, visible

    external = db.execute(
        """SELECT ref->>'tool' FROM mcp_expert
           WHERE (scope_id,resource_id,version)=(%s,%s,%s) AND trial_id IS NULL""",
        (scope.scope_id, target.resource_id, target.version),
    ).fetchone()
    if external:
        return {external[0]}
    names = set(visible(db, scope, target)) - {discovery.NAME}
    refs, _ = capabilities.expert_refs(db, scope, target.resource_id, target.version)
    for ref in refs:
        try:
            capabilities.definition(db, scope, ref)
        except capabilities.CapabilityDenied:
            continue
        names.add(ref.name)
    return names


def freeze(
    db, sid: int, task_id: int, step: TeamStep, *, instruction: str | None = None
) -> None:
    """Seal one authorized step after its edge and private instance have been issued."""
    row = db.execute(
        """SELECT c.source_id,c.org_id,c.workspace_id,c.principal_id,c.resource_id,c.version,
                  c.origin,c.candidate_id,p.read_only,p.allowed_tools
           FROM task_tool_policy c JOIN task_tool_policy p
             ON (p.scope_id,p.task_id)=(c.scope_id,c.source_id)
           WHERE (c.scope_id,c.task_id)=(%s,%s) AND c.instance_id IS NOT NULL AND p.admitted""",
        (sid, task_id),
    ).fetchone()
    candidate = step.candidate
    if not row or (row[6], row[7], row[5]) != (
        candidate.origin,
        int(candidate.id),
        candidate.version,
    ):
        raise Rejected(403, "delegate_denied", "委派目标、版本或实例与授权步骤不符。")
    source, org, workspace, principal, resource, version, _, _, inherited, ceiling = row
    scope = Scope(sid, org, workspace, principal)
    allowed = step.allowed_tools
    if allowed is not None:
        if (ceiling is not None and not set(allowed) <= set(ceiling)) or (
            allowed
            and not set(allowed) <= _available(db, scope, _Target(resource, version))
        ):
            raise Rejected(403, "delegate_denied", "步骤要求的工具超出了当前授权。")
    else:
        allowed = ceiling
    params = (sid, task_id)
    frozen = (
        source,
        step.key,
        candidate.model_dump(mode="json"),
        inherited or step.read_only,
        allowed,
        instruction,
    )
    db.execute(
        """INSERT INTO delegated_tools
               (scope_id,target_id,source_id,step_key,candidate,read_only,allowed_tools,instruction)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (*params, source, step.key, Jsonb(frozen[2]), *frozen[3:]),
    )
    if (
        db.execute(
            """SELECT source_id,step_key,candidate,read_only,allowed_tools,instruction
           FROM delegated_tools WHERE (scope_id,target_id)=(%s,%s)""",
            params,
        ).fetchone()
        != frozen
    ):
        raise Rejected(409, "delegate_conflict", "任务步骤已冻结，不能更改原授权。")

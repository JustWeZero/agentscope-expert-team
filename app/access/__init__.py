"""Permissions for local accounts, organization presets and workspace catalogs."""

from dataclasses import dataclass
from typing import Literal

from app.identity import Identity

Kind = Literal[
    "connection", "credential", "model", "preference", "prompt", "tool", "variable"
]
Action = Literal["read", "edit", "delete"]


@dataclass(frozen=True)
class Personal:
    org_id: int
    owner_id: int
    kind: Kind


@dataclass(frozen=True)
class Preset:
    org_id: int
    published: bool


@dataclass(frozen=True)
class Shared:
    org_id: int
    workspace_id: int
    published: bool


def allowed(user: Identity, action: Action, target: Personal | Preset | Shared) -> bool:
    scope = user.scope
    if target.org_id != scope.org_id or action not in ("read", "edit", "delete"):
        return False
    space = user.spaces[scope.workspace_id]
    if isinstance(target, Personal):
        return target.owner_id == scope.principal_id and (
            target.kind != "model" or space.kind == "personal"
        )
    if isinstance(target, Preset):
        return user.role in ("admin", "owner") or (
            action == "read" and target.published
        )
    return (
        space.kind != "personal"
        and target.workspace_id == scope.workspace_id
        and (space.is_admin or (action == "read" and target.published))
    )

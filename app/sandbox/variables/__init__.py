"""Private variable metadata and write-only host credentials."""

import ipaddress
import json
import re
from dataclasses import dataclass

from psycopg import Connection, errors

from app.access import Action, Personal, Preset, allowed, audit
from app.credentials import seal
from app.identity import Identity, Rejected
from app.storage import Scope

NAME = r"^[A-Z_][A-Z0-9_]{0,63}$"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
COLUMNS = "variable_id,org_id,workspace_id,owner_id,name,version"


def host_name(value: str) -> str:
    host = value.lower().removesuffix(".")
    if "%" in host:
        raise ValueError("scoped IP addresses are not host grants")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if len(host) > 253 or not all(_LABEL.fullmatch(label) for label in host.split(".")):
        raise ValueError("expected an exact hostname or IP address")
    return host


@dataclass(frozen=True)
class HostGrant:
    workspace_id: int
    host: str

    def __post_init__(self):
        object.__setattr__(self, "host", host_name(self.host))


@dataclass(frozen=True)
class Variable:
    id: int
    org_id: int
    workspace_id: int | None
    owner_id: int | None
    name: str
    version: int

    def binding(self, grant: HostGrant) -> str:
        return json.dumps(
            ["runtime-variable", self.org_id, self.workspace_id, self.owner_id,
             self.id, self.name, self.version, grant.workspace_id, grant.host],
            separators=(",", ":"),
        )

    def metadata(self, grants: list[dict]) -> dict:
        return {
            "variable_id": str(self.id),
            "scope": "personal" if self.owner_id is not None else "preset",
            "name": self.name,
            "version": self.version,
            "grants": grants,
        }


def bind(db: Connection, scope: Scope) -> None:
    db.execute(
        """SELECT set_config('app.org_id',%s,true),
                  set_config('app.workspace_id',%s,true),
                  set_config('app.principal_id',%s,true)""",
        (str(scope.org_id), str(scope.workspace_id), str(scope.principal_id)),
    )


def inventory(db: Connection, user: Identity) -> dict:
    manage = allowed(user, "edit", Preset(user.scope.org_id, True))
    rows = db.execute(
        """
        SELECT v.variable_id,v.org_id,v.workspace_id,v.owner_id,v.name,v.version,
               coalesce(jsonb_agg(jsonb_build_object(
                   'workspace_id',g.workspace_id::text,'host',g.host
               ) ORDER BY g.workspace_id,g.host) FILTER (WHERE g.host IS NOT NULL),'[]')
        FROM runtime_variable v LEFT JOIN runtime_variable_grant g USING(variable_id)
        WHERE v.owner_id IS NOT NULL OR %s OR g.workspace_id=%s
        GROUP BY v.variable_id ORDER BY v.owner_id NULLS LAST,v.name
        """,
        (manage, user.scope.workspace_id),
    ).fetchall()
    workspaces = []
    if manage:
        workspaces = [
            {"workspace_id": str(wid), "name": name, "kind": kind}
            for wid, name, kind in db.execute(
                """SELECT workspace_id,name,kind FROM workspace
                   WHERE org_id=%s AND archived_at IS NULL ORDER BY workspace_id""",
                (user.scope.org_id,),
            ).fetchall()
        ]
    return {
        "manage_presets": manage,
        "workspaces": workspaces,
        "variables": [Variable(*row[:-1]).metadata(row[-1]) for row in rows],
    }


def _authorize(user: Identity, action: Action, owner: int | None) -> None:
    org = user.scope.org_id
    target = Preset(org, True) if owner is None else Personal(org, owner, "variable")
    if not allowed(user, action, target):
        raise Rejected(403, "preset_forbidden", "仅组织管理员可管理预置变量。")


def _valid_grants(db: Connection, variable: Variable, grants: tuple[HostGrant, ...]) -> None:
    workspaces = {grant.workspace_id for grant in grants}
    if not workspaces or len(grants) != len(set(grants)):
        raise Rejected(422, "invalid_grants", "请提供互不重复的工作空间和主机。")
    if variable.workspace_id is not None and workspaces != {variable.workspace_id}:
        raise Rejected(403, "forbidden", "个人变量只可授权当前工作空间。")
    rows = db.execute(
        """SELECT workspace_id FROM workspace
           WHERE org_id=%s AND workspace_id=ANY(%s) AND archived_at IS NULL""",
        (variable.org_id, list(workspaces)),
    ).fetchall()
    if workspaces != {workspace for workspace, in rows}:
        raise Rejected(422, "invalid_grants", "请选择有效的工作空间。")


def _store(db: Connection, variable: Variable, value: str, grants: tuple[HostGrant, ...]) -> dict:
    for grant in grants:
        db.execute(
            """INSERT INTO runtime_variable_grant
               (variable_id,org_id,workspace_id,host,ciphertext) VALUES (%s,%s,%s,%s,%s)""",
            (variable.id, variable.org_id, grant.workspace_id, grant.host,
             seal(value, variable.binding(grant))),
        )
    return variable.metadata([
        {"workspace_id": str(grant.workspace_id), "host": grant.host}
        for grant in sorted(grants, key=lambda item: (item.workspace_id, item.host))
    ])


def create(
    db: Connection, user: Identity, name: str, value: str,
    grants: tuple[HostGrant, ...], *, preset: bool,
) -> dict:
    org, workspace, owner = user.scope.org_id, user.scope.workspace_id, user.scope.principal_id
    if preset:
        workspace = owner = None
    _authorize(user, "edit", owner)
    try:
        row = db.execute(
            f"""INSERT INTO runtime_variable(org_id,workspace_id,owner_id,name)
                VALUES (%s,%s,%s,%s) RETURNING {COLUMNS}""",
            (org, workspace, owner, name),
        ).fetchone()
    except errors.UniqueViolation:
        raise Rejected(409, "duplicate_variable", "此范围已有同名变量。") from None
    variable = Variable(*row)
    _valid_grants(db, variable, grants)
    result = _store(db, variable, value, grants)
    audit(db, user, "api", "variable.create", True, variable.id, variable.version)
    return result


def _locked(
    db: Connection, user: Identity, variable_id: int, version: int, action: Action,
) -> Variable:
    row = db.execute(
        f"SELECT {COLUMNS} FROM runtime_variable WHERE variable_id=%s",
        (variable_id,),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到变量，请刷新列表。")
    _authorize(user, action, row[3])
    row = db.execute(
        f"SELECT {COLUMNS} FROM runtime_variable WHERE variable_id=%s FOR UPDATE",
        (variable_id,),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到变量，请刷新列表。")
    variable = Variable(*row)
    if variable.version != version:
        raise Rejected(409, "variable_changed", "变量已更新，请刷新后重试。")
    return variable


def rotate(
    db: Connection, user: Identity, variable_id: int, version: int,
    value: str, grants: tuple[HostGrant, ...],
) -> dict:
    variable = _locked(db, user, variable_id, version, "edit")
    _valid_grants(db, variable, grants)
    row = db.execute(
        f"UPDATE runtime_variable SET version=version+1 WHERE variable_id=%s RETURNING {COLUMNS}",
        (variable.id,),
    ).fetchone()
    current = Variable(*row)
    db.execute("DELETE FROM runtime_variable_grant WHERE variable_id=%s", (variable.id,))
    result = _store(db, current, value, grants)
    audit(db, user, "api", "variable.rotate", True, current.id, current.version)
    return result


def revoke(
    db: Connection, user: Identity, variable_id: int, version: int, grant: HostGrant,
) -> None:
    variable = _locked(db, user, variable_id, version, "edit")
    result = db.execute(
        """DELETE FROM runtime_variable_grant WHERE variable_id=%s AND workspace_id=%s AND host=%s""",
        (variable.id, grant.workspace_id, grant.host),
    )
    if result.rowcount:
        audit(db, user, "api", "variable.revoke", True, variable.id, variable.version)


def delete(db: Connection, user: Identity, variable_id: int, version: int) -> None:
    variable = _locked(db, user, variable_id, version, "delete")
    db.execute("DELETE FROM runtime_variable WHERE variable_id=%s", (variable.id,))
    audit(db, user, "api", "variable.delete", True, variable.id, variable.version)

from psycopg import Connection

from app.identity import Identity, Rejected, tokens


def require_admin(user: Identity, wid: int) -> None:
    space = user.spaces.get(wid)
    if not space or not space.is_admin or space.kind == "personal":
        raise Rejected(403, "space_forbidden", "请联系该空间的管理员操作。")


def create(db: Connection, user: Identity, name: str) -> dict:
    if user.role == "member":
        raise Rejected(403, "space_forbidden", "请联系组织管理员创建共享空间。")
    org = user.scope.org_id
    wid = db.execute(
        "INSERT INTO workspace(org_id,kind,name) VALUES (%s,'shared',%s) RETURNING workspace_id",
        (org, name),
    ).fetchone()[0]
    db.execute(
        """
        INSERT INTO identity_membership(org_id,workspace_id,principal_id,is_admin)
        VALUES (%s,%s,%s,true)
        """,
        (org, wid, user.scope.principal_id),
    )
    return {"workspace_id": str(wid), "name": name, "kind": "shared", "is_admin": True}


def archive(db: Connection, user: Identity, wid: int, replacement: int | None) -> None:
    require_admin(user, wid)
    org = user.scope.org_id
    if user.spaces[wid].kind == "public":
        if user.role == "member":
            raise Rejected(403, "space_forbidden", "更换公共空间还需要组织管理权限。")
        if not replacement:
            raise Rejected(409, "replacement_required", "请先指定一个共享空间作为新公共空间。")
        require_admin(user, replacement)
        if replacement == wid:
            raise Rejected(409, "invalid_replacement", "请选择另一个共享空间。")
        revoked = db.execute(
            """
            SELECT 1 FROM identity_membership src JOIN identity_membership dst USING(org_id,principal_id)
            WHERE src.org_id=%s AND src.workspace_id=%s AND src.enabled
              AND dst.workspace_id=%s AND NOT dst.enabled LIMIT 1
            """,
            (org, wid, replacement),
        ).fetchone()
        if revoked:
            raise Rejected(409, "invalid_replacement", "目标空间曾移除公共成员，请改选其他共享空间。")
    elif replacement:
        raise Rejected(409, "invalid_replacement", "仅更换公共空间时需要指定替代空间。")

    db.execute(
        """
        UPDATE workspace SET kind='shared',archived_at=clock_timestamp()
        WHERE org_id=%s AND workspace_id=%s
        """,
        (org, wid),
    )
    if replacement:
        db.execute(
            """
            INSERT INTO identity_membership(org_id,workspace_id,principal_id)
            SELECT org_id,%s,principal_id FROM identity_membership
            WHERE org_id=%s AND workspace_id=%s AND enabled ON CONFLICT DO NOTHING
            """,
            (replacement, org, wid),
        )
        db.execute(
            "UPDATE workspace SET kind='public' WHERE org_id=%s AND workspace_id=%s",
            (org, replacement),
        )
        db.execute(
            """
            UPDATE identity_membership m SET is_admin=true FROM principal p
            WHERE m.org_id=%s AND m.workspace_id=%s AND p.is_owner
              AND (m.org_id,m.principal_id)=(p.org_id,p.principal_id)
            """,
            (org, replacement),
        )
    db.execute(
        "DELETE FROM space_invitation WHERE org_id=%s AND workspace_id IN (%s,%s)",
        (org, wid, replacement),
    )
    db.execute(
        """
        UPDATE identity_membership SET enabled=false,is_admin=false
        WHERE org_id=%s AND workspace_id=%s
        """,
        (org, wid),
    )
    tokens.revoke_workspace(db, org, wid)

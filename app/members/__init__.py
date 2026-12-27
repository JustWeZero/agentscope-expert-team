"""Directory entries, invitations and roles within one workspace."""

import base64

from psycopg import Connection

from app.identity import Identity, Rejected, tokens
from app.spaces.management import require_admin


def directory(db: Connection, user: Identity, wid: int, *, candidates=False) -> list:
    if wid not in user.spaces:
        raise Rejected(403, "space_forbidden", "无权访问此空间，请联系管理员。")
    if candidates:
        require_admin(user, wid)
    show_email = user.spaces[wid].is_admin and (not candidates or user.role != "member")
    rows = db.execute(
        """
        SELECT a.principal_id, v.png, CASE WHEN %s OR a.principal_id=%s THEN a.email END,
               coalesce(m.is_admin,false), i.principal_id IS NOT NULL
        FROM local_account a
        LEFT JOIN member_avatar v USING(org_id,principal_id)
        LEFT JOIN identity_membership m
          ON (m.org_id,m.principal_id,m.workspace_id)=(a.org_id,a.principal_id,%s) AND m.enabled
        LEFT JOIN space_invitation i
          ON (i.org_id,i.principal_id,i.workspace_id)=(a.org_id,a.principal_id,%s)
          AND i.expires_at>statement_timestamp()
        WHERE a.org_id=%s AND (m.principal_id IS NULL)=%s ORDER BY a.principal_id
        """,
        (show_email, user.scope.principal_id, wid, wid, user.scope.org_id, candidates),
    )
    result = []
    for person, png, email, admin, pending in rows:
        entry = {"principal_id": str(person)}
        if email:
            entry["email"] = email
        if png:
            entry["avatar"] = "data:image/png;base64," + base64.b64encode(png).decode()
        if candidates:
            entry["invited"] = pending
        else:
            entry["is_admin"] = admin
        result.append(entry)
    return result


def invite(db: Connection, user: Identity, wid: int, person: int) -> dict:
    require_admin(user, wid)
    target = user.scope.org_id, wid, person
    db.execute(
        """
        DELETE FROM space_invitation WHERE org_id=%s AND workspace_id=%s AND principal_id=%s
            AND expires_at<=statement_timestamp()
        """,
        target,
    )
    row = db.execute(
        """
        INSERT INTO space_invitation(org_id,workspace_id,principal_id,issued_by)
        SELECT org_id,%s,principal_id,%s FROM local_account
        WHERE org_id=%s AND principal_id=%s AND NOT EXISTS (
            SELECT FROM identity_membership WHERE org_id=%s AND workspace_id=%s
                AND principal_id=%s AND enabled
        ) ON CONFLICT DO NOTHING RETURNING expires_at
        """,
        (wid, user.scope.principal_id, user.scope.org_id, person, *target),
    ).fetchone()
    if not row:
        raise Rejected(409, "candidate_unavailable", "请刷新列表并选择尚未邀请的用户。")
    return {"principal_id": str(person), "expires_at": row[0]}


def change(db: Connection, user: Identity, wid: int, person: int, role: str | None) -> None:
    require_admin(user, wid)
    if person == user.scope.principal_id:
        raise Rejected(403, "space_forbidden", "不能修改自己的空间权限。")
    target = user.scope.org_id, wid, person
    changed = db.execute(
        """
        UPDATE identity_membership m SET enabled=%s,is_admin=%s
        WHERE org_id=%s AND workspace_id=%s AND principal_id=%s AND enabled
          AND NOT EXISTS (
              SELECT FROM principal p JOIN workspace w USING(org_id)
              WHERE p.org_id=m.org_id AND p.principal_id=m.principal_id AND p.is_owner
                AND w.workspace_id=m.workspace_id AND w.kind='public'
          )
        """,
        (role is not None, role == "admin", *target),
    )
    if not changed.rowcount:
        raise Rejected(403, "space_forbidden", "无法修改此成员，请核对成员列表和权限。")
    if role is None:
        tokens.revoke_workspace(db, *target)
    if role != "admin":
        db.execute(
            "DELETE FROM space_invitation WHERE org_id=%s AND workspace_id=%s AND issued_by=%s",
            target,
        )


def withdraw(db: Connection, user: Identity, wid: int, person: int) -> None:
    require_admin(user, wid)
    db.execute(
        "DELETE FROM space_invitation WHERE org_id=%s AND workspace_id=%s AND principal_id=%s",
        (user.scope.org_id, wid, person),
    )

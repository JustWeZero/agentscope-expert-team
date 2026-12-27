"""Local registration and single-use organization invitations."""

import secrets
from typing import Literal

from psycopg import Connection

from app.access import Preset, allowed, audit
from app.identity import (
    Identity,
    Rejected,
    authenticate,
    create_account,
    issue,
    normalize_email,
    password_record,
    require_state,
    token_hash,
)

Mode = Literal["closed", "invite_only", "open"]
Role = Literal["member", "admin"]


def mode(db: Connection) -> Mode:
    require_state(db, "ready")
    return db.execute("SELECT registration_mode FROM organization").fetchone()[0]


def manager(db: Connection, session: str) -> Identity:
    user = authenticate(db, session)
    if not allowed(user, "edit", Preset(user.scope.org_id, False)):
        raise Rejected(403, "registration_forbidden", "仅组织管理员可管理注册和邀请。")
    return user


def change_mode(db: Connection, session: str, value: Mode) -> Mode:
    with db.transaction():
        db.execute("SELECT 1 FROM organization FOR NO KEY UPDATE")
        user = manager(db, session)
        db.execute(
            "UPDATE organization SET registration_mode=%s WHERE org_id=%s",
            (value, user.scope.org_id),
        )
        audit(db, user, "api", "registration.update", True)
        return value


def lock_policy(db: Connection) -> tuple[int, Mode]:
    row = db.execute(
        "SELECT org_id, registration_mode FROM organization FOR SHARE"
    ).fetchone()
    if not row:
        raise Rejected(409, "setup_required", "请先完成首次设置。")
    return row


def require_open(policy: Mode) -> None:
    if policy == "closed":
        raise Rejected(403, "registration_closed", "注册已关闭，已有账号仍可登录。")


def invite(db: Connection, session: str, email: str, role: Role) -> dict:
    with db.transaction():
        org, policy = lock_policy(db)
        user = manager(db, session)
        require_open(policy)
        email = normalize_email(email)
        if db.execute("SELECT 1 FROM local_account WHERE email=%s", (email,)).fetchone():
            raise Rejected(409, "account_exists", "此邮箱已有账号，请直接登录。")
        token = secrets.token_urlsafe(32)
        invitation, issued, expires = db.execute(
            """
            INSERT INTO registration_invitation(token_hash, org_id, issued_by, email, role)
            VALUES (%s,%s,%s,%s,%s) RETURNING invitation_id, issued_at, expires_at
            """,
            (token_hash(token), org, user.scope.principal_id, email, role),
        ).fetchone()
        audit(db, user, "api", "registration.invite", True, invitation)
        return {
            "invitation_id": str(invitation),
            "invite_token": token,
            "email": email,
            "role": role,
            "issued_at": issued,
            "expires_at": expires,
        }


def register(db: Connection, email: str, password: str, invite_token: str, old: str):
    with db.transaction():
        require_state(db, "ready")
        org, policy = lock_policy(db)
        require_open(policy)
        email = normalize_email(email)
        invitation = None
        role = "member"
        if invite_token:
            row = db.execute(
                """
                SELECT invitation_id, role FROM registration_invitation
                WHERE org_id=%s AND token_hash=%s AND email=%s
                    AND redeemed_by IS NULL AND issued_at <= clock_timestamp()
                    AND expires_at > clock_timestamp()
                FOR UPDATE
                """,
                (org, token_hash(invite_token), email),
            ).fetchone()
            if not row:
                raise Rejected(403, "invalid_invite", "邀请码无效、已用、过期或与邮箱不符。")
            invitation, role = row
        elif policy == "invite_only":
            raise Rejected(403, "invite_required", "请输入管理员提供的邀请码。")
        record = password_record(password)
        public = db.execute(
            "SELECT workspace_id FROM workspace WHERE org_id=%s AND kind='public'",
            (org,),
        ).fetchone()[0]
        person = db.execute(
            "INSERT INTO principal(org_id,is_admin) VALUES (%s,%s) RETURNING principal_id",
            (org, role == "admin"),
        ).fetchone()[0]
        user = create_account(db, org, person, public, email, record)
        if invitation is not None:
            redeemed = db.execute(
                """
                UPDATE registration_invitation SET redeemed_by=%s
                WHERE invitation_id=%s AND expires_at > clock_timestamp()
                """,
                (person, invitation),
            )
            if not redeemed.rowcount:
                raise Rejected(403, "invalid_invite", "邀请码已过期，请向管理员申请新码。")
        return issue(db, user, old)

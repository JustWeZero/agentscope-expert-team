"""Local authentication for the single organization."""

import hashlib
import os
import re
import secrets
from dataclasses import dataclass
from typing import Literal

from psycopg import Connection

from app.spaces.landing import accept_invitation
from app.storage import Scope


class Rejected(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)


def state(db: Connection) -> str:
    return db.execute("""
        SELECT CASE
          WHEN NOT EXISTS (SELECT FROM organization) THEN 'required'
          WHEN EXISTS (
            SELECT FROM principal p JOIN local_account a USING(org_id, principal_id)
            JOIN identity_membership m USING(org_id, principal_id)
            JOIN workspace w USING(org_id, workspace_id)
            WHERE p.is_owner AND (w.kind='public' OR w.personal_owner=p.principal_id)
            GROUP BY p.org_id, p.principal_id HAVING count(*)=2
          ) THEN 'ready'
          ELSE 'recovery' END
        """).fetchone()[0]


def require_state(db: Connection, expected: str) -> None:
    current = state(db)
    if current == expected:
        return
    if current == "required":
        raise Rejected(409, "setup_required", "请先完成首次设置。")
    if current == "ready":
        raise Rejected(409, "already_setup", "已有用户完成设置，请登录。")
    raise Rejected(409, "recovery", "安装数据不完整，请联系部署方恢复后重试。")


def needs_key() -> bool:
    return bool(os.getenv("SETUP_KEY")) or os.getenv("ALLOW_KEYLESS_SETUP") != "1"


def normalize_email(email: str) -> str:
    value = email.strip().lower()
    local, _, domain = value.partition("@")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (
        len(value) > 254
        or len(local) > 64
        or not re.fullmatch(r"[a-z0-9_+%-]+(?:\.[a-z0-9_+%-]+)*", local)
        or not re.fullmatch(rf"{label}(?:\.{label})+", domain)
    ):
        raise Rejected(422, "invalid_email", "请输入有效的邮箱地址。")
    return value


def derive(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def password_record(password: str) -> tuple[bytes, bytes]:
    if not re.fullmatch(r"(?=.*[A-Za-z])(?=.*[0-9])[A-Za-z0-9]{8,128}", password):
        raise Rejected(
            422,
            "invalid_password",
            "密码须为 8 至 128 位，只能使用英文字母和数字，且两者都要有。",
        )
    salt = secrets.token_bytes(16)
    return salt, derive(password, salt)


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


@dataclass(frozen=True)
class Workspace:
    kind: Literal["public", "shared", "personal"]
    name: str | None
    is_admin: bool


@dataclass(frozen=True)
class Identity:
    scope: Scope
    email: str
    role: Literal["owner", "admin", "member"]
    spaces: dict[int, Workspace]

    def public(self):
        return {
            "org_id": str(self.scope.org_id),
            "principal_id": str(self.scope.principal_id),
            "email": self.email,
            "is_owner": self.role == "owner",
            "role": self.role,
            "workspace_id": str(self.scope.workspace_id),
            "managed_workspace_ids": [
                str(wid) for wid, space in self.spaces.items() if space.is_admin
            ],
            "workspaces": [
                {
                    "workspace_id": str(wid),
                    "kind": space.kind,
                    "name": space.name,
                }
                for wid, space in self.spaces.items()
            ],
        }


def resolve(
    db: Connection,
    org: int,
    person: int,
    preferred: int,
    *,
    explicit=False,
    link: int | None = None,
) -> Identity:
    rows = db.execute(
        """
        SELECT m.scope_id, w.workspace_id, w.kind, a.email,
            CASE WHEN p.is_owner THEN 'owner' WHEN p.is_admin THEN 'admin' ELSE 'member' END,
            w.name, m.is_admin
        FROM identity_membership m JOIN workspace w USING(org_id,workspace_id)
        JOIN principal p USING(org_id, principal_id)
        JOIN local_account a USING(org_id, principal_id)
        WHERE m.org_id=%s AND m.principal_id=%s AND m.enabled AND w.archived_at IS NULL
        ORDER BY w.kind='public' DESC, w.workspace_id
        FOR SHARE OF m,p
    """,
        (org, person),
    ).fetchall()
    available = {row[1]: row for row in rows}
    if not rows or (explicit and preferred not in available):
        raise Rejected(403, "forbidden", "无权访问此空间，请联系管理员。")
    target = link if not explicit and link in available else preferred
    scope_id, wid, _, email, role, *_ = available.get(target, rows[0])
    return Identity(
        Scope(scope_id, org, wid, person),
        email,
        role,
        {wid: Workspace(kind, name, admin) for _, wid, kind, _, _, name, admin in rows},
    )


def logout(db: Connection, token: str) -> None:
    if token:
        db.execute(
            "DELETE FROM login_session WHERE token_hash=%s", (token_hash(token),)
        )


def issue(db: Connection, identity: Identity, old: str) -> tuple[Identity, str]:
    logout(db, old)
    db.execute("DELETE FROM login_session WHERE expires_at <= statement_timestamp()")
    token = secrets.token_urlsafe(32)
    scope = identity.scope
    db.execute(
        """
        INSERT INTO login_session(token_hash,org_id,principal_id,workspace_id)
        VALUES (%s,%s,%s,%s)
    """,
        (token_hash(token), scope.org_id, scope.principal_id, scope.workspace_id),
    )
    return identity, token


def create_account(
    db: Connection,
    org: int,
    person: int,
    public: int,
    email: str,
    password: tuple[bytes, bytes],
) -> Identity:
    personal = db.execute(
        """
        INSERT INTO workspace(org_id,kind,personal_owner)
        VALUES (%s,'personal',%s) RETURNING workspace_id
        """,
        (org, person),
    ).fetchone()[0]
    db.execute(
        """
        INSERT INTO identity_membership(org_id,workspace_id,principal_id,is_admin)
        SELECT org_id,%s,principal_id,is_owner FROM principal WHERE org_id=%s AND principal_id=%s
        UNION ALL SELECT %s,%s,%s,false
        """,
        (public, org, person, org, personal, person),
    )
    account = db.execute(
        """
        INSERT INTO local_account(org_id,principal_id,email,salt,password_hash,last_workspace_id)
        VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (email) DO NOTHING
        """,
        (org, person, email, *password, public),
    )
    if not account.rowcount:
        raise Rejected(409, "account_exists", "此邮箱已有账号，请直接登录。")
    return resolve(db, org, person, public)


def setup(db: Connection, email: str, password: str, key: str, old: str):
    require_state(db, "required")
    if needs_key():
        expected = os.getenv("SETUP_KEY", "")
        if not expected.strip():
            raise Rejected(503, "setup_key_unavailable", "请联系部署方配置安装密钥。")
        if not secrets.compare_digest(key.encode(), expected.encode()):
            raise Rejected(
                403, "invalid_setup_key", "安装密钥缺失或错误，请向部署方确认。"
            )
    email = normalize_email(email)
    record = password_record(password)
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended('aet.setup',0))")
        require_state(db, "required")
        org = db.execute(
            "INSERT INTO organization DEFAULT VALUES RETURNING org_id"
        ).fetchone()[0]
        owner = db.execute(
            "INSERT INTO principal(org_id,is_owner) VALUES (%s,true) RETURNING principal_id",
            (org,),
        ).fetchone()[0]
        public = db.execute(
            """
            INSERT INTO workspace(org_id,kind) VALUES (%s,'public') RETURNING workspace_id
        """,
            (org,),
        ).fetchone()[0]
        return issue(db, create_account(db, org, owner, public, email, record), old)


def login(db: Connection, email: str, password: str, old: str, link: int | None = None):
    require_state(db, "ready")
    row = db.execute(
        """
        SELECT org_id,principal_id,last_workspace_id,salt,password_hash
        FROM local_account WHERE email=%s
    """,
        (normalize_email(email),),
    ).fetchone()
    digest = derive(password, row[3] if row else bytes(16))
    if not row or not secrets.compare_digest(digest, row[4]):
        raise Rejected(401, "invalid_credentials", "邮箱或密码错误，请重新输入。")
    with db.transaction():
        org, person, last = row[:3]
        destination = accept_invitation(db, org, person) or link
        user = resolve(db, org, person, last, link=destination)
        result = issue(db, user, old)
        if user.scope.workspace_id != last:
            remember_workspace(db, user.scope)
        return result


def remember_workspace(db: Connection, scope: Scope) -> None:
    db.execute(
        """
        UPDATE local_account SET last_workspace_id=%s
        WHERE org_id=%s AND principal_id=%s
        """,
        (scope.workspace_id, scope.org_id, scope.principal_id),
    )


def authenticate(db: Connection, token: str, target: int | None = None) -> Identity:
    digest = token_hash(token)
    with db.transaction():
        row = db.execute(
            """
            WITH locked AS MATERIALIZED (
                SELECT org_id,principal_id,workspace_id,expires_at FROM login_session
                WHERE token_hash=%s FOR UPDATE
            )
            SELECT org_id,principal_id,workspace_id FROM locked WHERE expires_at>clock_timestamp()
            """,
            (digest,),
        ).fetchone()
        if not row:
            raise Rejected(401, "unauthenticated", "请重新登录。")
        require_state(db, "ready")
        org, person, current = row
        identity = resolve(
            db, org, person, target or current, explicit=target is not None
        )
        chosen = identity.scope.workspace_id
        if chosen != current:
            db.execute(
                "UPDATE login_session SET workspace_id=%s WHERE token_hash=%s",
                (chosen, digest),
            )
        if target is not None:
            remember_workspace(db, identity.scope)
        return identity

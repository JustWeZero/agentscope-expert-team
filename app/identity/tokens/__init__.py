"""Personal API keys bind one member to the workspace selected at issuance."""

import secrets
from dataclasses import replace
from datetime import datetime

from psycopg import Connection
from psycopg.rows import dict_row

from app import identity
from app.identity import Rejected
from app.storage import Scope

_METADATA = """
    key_id::text, name, workspace_id::text, issued_at, expires_at, revoked_at,
    CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
         WHEN expires_at <= statement_timestamp() THEN 'expired'
         ELSE 'active' END AS status
"""


def issue(db: Connection, scope: Scope, name: str, expires: datetime) -> dict:
    secret = "aet_" + secrets.token_urlsafe(32)
    with db.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            f"""
            INSERT INTO personal_api_key
                (token_hash, org_id, principal_id, workspace_id, name, expires_at)
            SELECT %s,%s,%s,%s,%s,%s WHERE %s > clock_timestamp()
            RETURNING {_METADATA}
            """,
            (
                identity.token_hash(secret), scope.org_id, scope.principal_id,
                scope.workspace_id, name, expires, expires,
            ),
        ).fetchone()
    if not row:
        raise Rejected(422, "invalid_expiry", "到期时间必须晚于当前时间。")
    return {**row, "token": secret}


def list_keys(db: Connection, scope: Scope) -> list[dict]:
    with db.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"""
            SELECT {_METADATA} FROM personal_api_key
            WHERE org_id=%s AND principal_id=%s ORDER BY key_id DESC
            """,
            (scope.org_id, scope.principal_id),
        ).fetchall()


def revoke(db: Connection, scope: Scope, key_id: int) -> None:
    row = db.execute(
        """
        SELECT revoked_at FROM personal_api_key
        WHERE org_id=%s AND principal_id=%s AND key_id=%s FOR UPDATE
        """,
        (scope.org_id, scope.principal_id, key_id),
    ).fetchone()
    if not row:
        raise Rejected(404, "not_found", "找不到此密钥。")
    if row[0] is None:
        db.execute(
            "UPDATE personal_api_key SET revoked_at=clock_timestamp() WHERE key_id=%s",
            (key_id,),
        )


def revoke_workspace(
    db: Connection, org: int, workspace: int, principal: int | None = None
) -> None:
    db.execute(
        """
        UPDATE personal_api_key SET revoked_at=clock_timestamp()
        WHERE org_id=%s AND workspace_id=%s AND revoked_at IS NULL
          AND principal_id=coalesce(%s, principal_id)
        """,
        (org, workspace, principal),
    )


def authenticate(db: Connection, token: str) -> identity.Identity:
    with db.transaction():
        # Space mutations lock the organization before touching memberships or keys.
        db.execute("SELECT 1 FROM organization FOR SHARE")
        row = db.execute(
            """
            WITH locked AS MATERIALIZED (
                SELECT org_id, principal_id, workspace_id, expires_at FROM personal_api_key
                WHERE token_hash=%s AND revoked_at IS NULL FOR SHARE
            )
            SELECT org_id, principal_id, workspace_id FROM locked WHERE expires_at>clock_timestamp()
            """,
            (identity.token_hash(token),),
        ).fetchone()
        if not row:
            raise Rejected(401, "unauthenticated", "密钥无效、已过期或已撤销。")
        identity.require_state(db, "ready")
        user = identity.resolve(db, *row, explicit=True)
        workspace = user.scope.workspace_id
        return replace(user, spaces={workspace: user.spaces[workspace]})

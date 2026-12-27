from psycopg import Connection


def accept_invitation(db: Connection, org: int, person: int) -> int | None:
    db.execute("SELECT 1 FROM organization WHERE org_id=%s FOR SHARE", (org,))
    invitation = db.execute(
        """
        DELETE FROM space_invitation WHERE (org_id,workspace_id,principal_id) = (
            SELECT i.org_id, i.workspace_id, i.principal_id
            FROM space_invitation i JOIN workspace w USING(org_id,workspace_id)
            JOIN identity_membership m ON (m.org_id,m.workspace_id,m.principal_id)=
                (i.org_id,i.workspace_id,i.issued_by)
            WHERE i.org_id=%s AND i.principal_id=%s AND i.expires_at>clock_timestamp()
              AND m.enabled AND m.is_admin AND w.archived_at IS NULL
            ORDER BY i.expires_at DESC, i.workspace_id LIMIT 1
        ) RETURNING workspace_id
        """,
        (org, person),
    ).fetchone()
    if not invitation:
        return None
    wid = invitation[0]
    key = org, wid, person
    updated = db.execute(
        """
        UPDATE identity_membership SET enabled=true,is_admin=false
        WHERE org_id=%s AND workspace_id=%s AND principal_id=%s AND NOT enabled
        """,
        key,
    )
    if not updated.rowcount:
        db.execute(
            """
            INSERT INTO identity_membership(org_id,workspace_id,principal_id)
            VALUES (%s,%s,%s) ON CONFLICT DO NOTHING
            """,
            key,
        )
    return wid

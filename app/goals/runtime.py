"""Resolve immutable source material inside the runner's existing authorization fence."""

from app.goals import valid
from app.results import _body
from contracts.models import Blocked


def require(db, sid, root):
    if not valid(db, sid, root):
        raise Blocked("binding_revoked")


def references(db, sid, root):
    require(db, sid, root)
    inputs = db.execute(
        """SELECT artifact_id,version,body,content,structured,
        name,mime,object_key,digest,size_bytes FROM goal_material
        WHERE scope_id=%s AND root_id=%s ORDER BY input_no""",
        (sid, root),
    ).fetchall()
    documents = []
    files = []
    for (
        aid,
        version,
        answer,
        content,
        structured,
        name,
        mime,
        obj,
        digest,
        size,
    ) in inputs:
        if obj:
            files.append((name, mime, obj, digest, size))
        else:
            documents.append(
                (
                    f"只读成果 {aid} · v{version}",
                    _body(answer, content, structured, None, None),
                )
            )
    return tuple(documents), files

"""Reach immutable file pins through the active native tool call and lease."""

import re
from contextlib import contextmanager

from app import files
from app.identity import Rejected
from app.tools import Denied, authorize, native


def path(fid, edition):
    return f"managed/{fid}/v{edition}"


def receipt(turn, call_id):
    if not turn.db.execute("SELECT to_regclass('public.work_version')").fetchone()[0]:
        return None
    row = turn.db.execute(
        """SELECT v.file_id,v.version,v.digest,v.size_bytes,
                  CASE WHEN v.conflict THEN (
                      SELECT max(k.version) FROM work_version k WHERE (k.scope_id,k.root_id,k.file_id)=
                          (v.scope_id,v.root_id,v.file_id) AND NOT k.conflict AND k.version<v.version
                  ) ELSE v.version END AS latest
           FROM work_version v WHERE (v.scope_id,v.root_id,v.writer_task,v.call_id)=(%s,%s,%s,%s)""",
        (turn.key[0], int(turn.msg.root_id), turn.key[1], call_id),
    ).fetchone()
    if not row:
        return None
    fid, edition, digest, size, latest = row
    return files.result(fid, edition, latest) | {
        "path": path(fid, edition),
        "latest_path": path(fid, latest),
        "sha256": digest.hex(),
        "bytes": size,
    }


@contextmanager
def authorized(turn, expected, pending, action):
    with turn.authorized() as scope:
        if scope != expected or action != pending.name:
            raise Denied
        pair = turn.db.execute(
            """SELECT source_id,source_version FROM tool_call
               WHERE (scope_id,task_id,attempt_no,call_id,writer_epoch)=(%s,%s,%s,%s,%s)
                 AND started_at IS NOT NULL AND finished_at IS NULL""",
            (*turn.key, pending.id, turn.epoch),
        ).fetchone()
        if not pair:
            raise Denied
        binding = native.Native(*pair, action)
        if binding.source != pending.source:
            raise Denied
        authorize(turn, scope, binding)
        yield turn.db


def listing(turn, scope, pending):
    with authorized(turn, scope, pending, "file_list") as db:
        if not db.execute("SELECT to_regclass('public.work_file')").fetchone()[0]:
            return []
        return [
            {
                "name": name,
                "path": path(fid, version),
                "mime": mime,
                "version": version,
                "bytes": size,
                "sha256": digest.hex(),
            }
            for fid, name, mime, version, size, digest in db.execute(
                """SELECT f.file_id,f.name,f.mime,f.version,v.size_bytes,v.digest
                   FROM work_file f JOIN work_version v USING(scope_id,root_id,file_id,version)
                   WHERE (f.scope_id,f.root_id,f.revision_no)=(%s,%s,%s) AND f.deleted_at IS NULL
                     AND (v.writer_task IS NULL OR EXISTS (SELECT FROM work_authors a
                           WHERE (a.scope_id,a.root_id,a.task_id)=(f.scope_id,f.root_id,v.writer_task)
                             AND a.editable))
                   ORDER BY f.file_id""",
                (scope.scope_id, int(turn.msg.root_id), turn.msg.revision_no),
            )
        ]


def _pinned(db, key, edition, revision):
    if not db.execute(
        """SELECT 1 FROM work_file WHERE (scope_id,root_id,file_id,revision_no)=(%s,%s,%s,%s)""",
        (*key, revision),
    ).fetchone():
        raise Denied
    _, mime, content = files.version(db, key, edition)
    if mime not in files.TEXT:
        raise Denied
    return content


def _record(turn, pending, key, edition):
    turn.db.execute(
        """INSERT INTO work_access(scope_id,root_id,file_id,version,task_id,call_id)
           VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
        (*key, edition, turn.key[1], pending.id),
    )


def _edit(text, args):
    lines = text.splitlines(keepends=True)
    matches = [
        n for n, line in enumerate(lines, 1) if line.rstrip("\r\n") == args.before
    ]
    if matches != [args.line] or (args.after + "x").splitlines() != [args.after + "x"]:
        return None
    lines[args.line - 1] = args.after + lines[args.line - 1][len(args.before) :]
    return "".join(lines)


def dispatch(turn, scope, pending, action, args):
    pin = re.fullmatch(r"managed/([1-9][0-9]{0,18})/v([1-9][0-9]{0,9})", args.path)
    if not pin or action not in ("file_read", "file_search", "file_edit"):
        raise Denied
    fid, edition = map(int, pin.groups())
    if fid >= 2**63 or edition >= 2**31:
        raise Denied
    key = (scope.scope_id, int(turn.msg.root_id), fid)
    try:
        with authorized(turn, scope, pending, action) as db:
            if action == "file_edit" and (sealed := receipt(turn, pending.id)):
                return sealed
            content = _pinned(db, key, edition, turn.msg.revision_no)
        if content.digest.hex() != args.sha256:
            return {"status": "conflict"}
        text = files.read(content).decode("utf8")
        if action == "file_edit":
            replacement = _edit(text, args)
            if replacement is None:
                return {"status": "conflict", "reason": "line_mismatch"}
            if len(replacement) > files.MAX_CHARS or "\0" in replacement:
                return {"error": "invalid_arguments"}
            body = files.Change(text=replacement, expected_version=edition)
            with (
                files.staged(body.text) as staged,
                authorized(turn, scope, pending, action) as db,
            ):
                if _pinned(db, key, edition, turn.msg.revision_no) != content:
                    raise Denied
                files.publish(
                    db, key, body, staged, writer=turn.key[1], call_id=pending.id
                )
                _record(turn, pending, key, edition)
                return receipt(turn, pending.id)
        with authorized(turn, scope, pending, action) as db:
            if _pinned(db, key, edition, turn.msg.revision_no) != content:
                raise Denied
            _record(turn, pending, key, edition)
        lines = text.splitlines(keepends=True)
        if action == "file_search":
            hits = [n for n, line in enumerate(lines, 1) if args.query in line]
            return {
                "matches": hits[:256],
                "has_more": len(hits) > 256,
                "sha256": args.sha256,
            }
        if args.start > len(lines) + 1:
            return {"error": "invalid_arguments"}
        end = args.start - 1 + args.lines
        return {
            "text": "".join(lines[args.start - 1 : end]),
            "start": args.start,
            "total": len(lines),
            "has_more": end < len(lines),
            "sha256": args.sha256,
        }
    except Rejected as exc:
        if exc.status == 409:
            return {"status": "conflict"}
        raise Denied from exc

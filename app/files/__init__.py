"""Immutable work-file versions within one authorized root and revision."""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from psycopg.rows import dict_row
from pydantic import Field, field_validator

from app.checkpoints import Blocked
from app.conversations import files as storage
from app.identity import Rejected
from app.models.disclosure import UNKNOWN, service_name
from contracts.tasks import Version, Wire

TEXT = ("text/plain", "text/markdown")
MAX_CHARS = 1_000_000


class Text(Wire):
    text: str = Field(max_length=MAX_CHARS)

    @field_validator("text")
    @classmethod
    def valid_text(cls, value):
        if "\0" in value:
            raise ValueError("NUL in text")
        value.encode("utf-8")
        return value


class Create(Text):
    name: str = Field(min_length=1, max_length=160)
    mime: Literal["text/plain", "text/markdown"]

    @field_validator("name")
    @classmethod
    def valid_name(cls, name):
        if (
            not name.strip()
            or not name.isprintable()
            or name in (".", "..")
            or any(c in "/\\:" for c in name)
        ):
            raise ValueError("name must be a single filename")
        return name


class Change(Text):
    expected_version: Version
    merge_version: Version | None = None


@dataclass(frozen=True)
class Content:
    key: str
    digest: bytes
    size: int


@contextmanager
def staged(text: str):
    raw = text.encode("utf-8")
    store, key, digest = storage.put(raw)
    try:
        yield Content(key, digest, len(raw))
    except Exception:
        storage.discard(store, key)
        raise


def read(content):
    try:
        return storage.store().get(content.key, content.digest.hex(), content.size)
    except Blocked:
        raise Rejected(
            503, "storage_unavailable", "文件版本暂时无法核验，请稍后重试。"
        ) from None


def missing():
    return Rejected(404, "not_found", "找不到当前授权的工作文件版本。")


def root(db, sid, rid):
    row = db.execute(
        """SELECT r.revision_no FROM root_task r JOIN conversation c USING(scope_id,conversation_id)
           WHERE (r.scope_id,r.root_id)=(%s,%s) AND c.trial_id IS NULL
             AND EXISTS (SELECT FROM work_authors a WHERE (a.scope_id,a.root_id,a.revision_no)=
                (r.scope_id,r.root_id,r.revision_no))""",
        (sid, rid),
    ).fetchone()
    if not row:
        raise missing()
    return row[0]


def catalog(db, sid, rid=None):
    if rid is not None:
        root(db, sid, rid)
    with db.cursor(row_factory=dict_row) as cur:
        return cur.execute(
            """SELECT f.root_id::text,r.conversation_id::text,f.file_id::text,f.name,f.mime,
                      f.version,v.size_bytes,f.deleted_at IS NOT NULL AS deleted,f.updated_at,
                      (SELECT count(*) FROM work_version x WHERE (x.scope_id,x.root_id,x.file_id)=
                          (f.scope_id,f.root_id,f.file_id) AND x.conflict AND x.merged_into IS NULL) AS conflicts
               FROM work_file f JOIN root_task r USING(scope_id,root_id)
               JOIN work_version v USING(scope_id,root_id,file_id,version)
               WHERE f.scope_id=%s AND (%s::bigint IS NULL OR f.root_id=%s)
                 AND EXISTS (SELECT FROM work_authors a WHERE (a.scope_id,a.root_id,a.revision_no)=
                       (f.scope_id,f.root_id,f.revision_no) AND
                       (v.writer_task IS NULL OR (a.task_id=v.writer_task AND a.editable)))
               ORDER BY f.updated_at DESC,f.file_id DESC""",
            (sid, rid, rid),
        ).fetchall()


def history(db, key):
    sid, rid, fid = key
    item = next(
        (row for row in catalog(db, sid, rid) if row["file_id"] == str(fid)), None
    )
    if not item:
        raise missing()
    with db.cursor(row_factory=dict_row) as cur:
        item["versions"] = cur.execute(
            """WITH authors AS MATERIALIZED (SELECT * FROM work_authors WHERE scope_id=%s AND root_id=%s)
               SELECT v.version,v.base_version,v.merged_into,v.size_bytes,v.created_at,
                      CASE WHEN v.conflict THEN 'conflict' ELSE 'published' END AS status,
                      coalesce(a.author,CASE WHEN v.from_input THEN '本人上传' ELSE '本人' END) AS author,
                      ARRAY(SELECT DISTINCT CASE WHEN x.recipient='model' THEN t.author||'的绑定模型'
                                                ELSE t.author::text END
                            FROM work_recipients x JOIN authors t USING(scope_id,root_id,task_id)
                            WHERE (x.scope_id,x.root_id,x.file_id,x.version)=
                               (v.scope_id,v.root_id,v.file_id,v.version) ORDER BY 1) AS recipients,
                      ARRAY(SELECT DISTINCT jsonb_build_array(d.model_service,d.provider,d.model)
                            FROM work_recipients x JOIN authors a USING(scope_id,root_id,task_id)
                            JOIN task t USING(scope_id,root_id,task_id)
                            LEFT JOIN model_disclosure d ON (d.scope_id,d.resource_id,d.version)=
                               (t.scope_id,t.resource_id,t.version)
                            WHERE x.recipient='model' AND (x.scope_id,x.root_id,x.file_id,x.version)=
                               (v.scope_id,v.root_id,v.file_id,v.version)) AS model_services
               FROM work_version v LEFT JOIN authors a ON
                   (a.scope_id,a.root_id,a.task_id)=(v.scope_id,v.root_id,v.writer_task)
               WHERE (v.scope_id,v.root_id,v.file_id)=(%s,%s,%s)
                 AND (v.writer_task IS NULL OR a.editable)
               ORDER BY v.version DESC""",
            (sid, rid, *key),
        ).fetchall()
    for edition in item["versions"]:
        edition["model_services"] = sorted({
            label or service_name(provider, model) or UNKNOWN
            for label, provider, model in edition["model_services"]
        })
    return item


def version(db, key, edition):
    row = db.execute(
        """SELECT f.name,f.mime,v.object_key,v.digest,v.size_bytes
           FROM work_file f JOIN work_version v USING(scope_id,root_id,file_id)
           WHERE (f.scope_id,f.root_id,f.file_id,v.version)=(%s,%s,%s,%s)
             AND EXISTS (SELECT FROM work_authors a WHERE (a.scope_id,a.root_id,a.revision_no)=
                 (f.scope_id,f.root_id,f.revision_no) AND
                 (v.writer_task IS NULL OR (a.task_id=v.writer_task AND a.editable)))""",
        (*key, edition),
    ).fetchone()
    if not row:
        raise missing()
    return row[0], row[1], Content(*row[2:])


def result(fid, edition, latest):
    return {
        "file_id": str(fid),
        "version": edition,
        "latest_version": latest,
        "status": "published" if latest == edition else "conflict",
    }


def create(db, sid, rid, body, content):
    revision = root(db, sid, rid)
    fid = db.execute(
        """INSERT INTO work_file(scope_id,root_id,revision_no,name,mime)
           VALUES(%s,%s,%s,%s,%s) RETURNING file_id""",
        (sid, rid, revision, body.name, body.mime),
    ).fetchone()[0]
    db.execute(
        """INSERT INTO work_version(scope_id,root_id,file_id,version,object_key,digest,size_bytes)
           VALUES(%s,%s,%s,1,%s,%s,%s)""",
        (sid, rid, fid, content.key, content.digest, content.size),
    )
    return result(fid, 1, 1)


def lock(db, key):
    row = db.execute(
        """SELECT version,mime,deleted_at FROM work_file
           WHERE (scope_id,root_id,file_id)=(%s,%s,%s) FOR UPDATE""",
        key,
    ).fetchone()
    if not row:
        raise missing()
    edition, mime, deleted = row
    if deleted:
        raise Rejected(409, "file_deleted", "该文件已删除，可在历史中查看原版。")
    version(db, key, edition)
    return edition, mime


def publish(db, key, body, content, *, writer=None, call_id=None):
    current, mime = lock(db, key)
    if mime not in TEXT:
        raise Rejected(422, "invalid_mime", "仅支持修改 UTF-8 文本。")
    version(db, key, body.expected_version)
    if not db.execute(
        """SELECT 1 FROM work_version WHERE (scope_id,root_id,file_id,version)=(%s,%s,%s,%s)
           AND NOT conflict""",
        (*key, body.expected_version),
    ).fetchone():
        raise Rejected(409, "invalid_base", "请以已发布版本作为修改基准。")
    if body.merge_version is not None:
        version(db, key, body.merge_version)
        if not db.execute(
            """SELECT 1 FROM work_version WHERE (scope_id,root_id,file_id,version)=(%s,%s,%s,%s)
               AND conflict AND merged_into IS NULL""",
            (*key, body.merge_version),
        ).fetchone():
            raise Rejected(
                409, "conflict_unavailable", "该冲突版本已处理或不是待合入的修改。"
            )
    conflict = current != body.expected_version
    edition = db.execute(
        """INSERT INTO work_version(scope_id,root_id,file_id,version,base_version,conflict,
                                    object_key,digest,size_bytes,writer_task,call_id)
           SELECT %s,%s,%s,max(version)+1,%s,%s,%s,%s,%s,%s,%s FROM work_version
           WHERE (scope_id,root_id,file_id)=(%s,%s,%s) RETURNING version""",
        (
            *key,
            body.expected_version,
            conflict,
            content.key,
            content.digest,
            content.size,
            writer,
            call_id,
            *key,
        ),
    ).fetchone()[0]
    if not conflict:
        current = edition
        if body.merge_version is not None:
            db.execute(
                """UPDATE work_version SET merged_into=%s WHERE
                   (scope_id,root_id,file_id,version)=(%s,%s,%s,%s)""",
                (edition, *key, body.merge_version),
            )
    db.execute(
        """UPDATE work_file SET version=%s,updated_at=clock_timestamp()
           WHERE (scope_id,root_id,file_id)=(%s,%s,%s)""",
        (current, *key),
    )
    return result(key[2], edition, current)


def delete(db, key, expected):
    latest, _ = lock(db, key)
    if latest != expected:
        raise Rejected(409, "file_conflict", "文件已更新，请核对最新版本。")
    db.execute(
        """UPDATE work_file SET deleted_at=clock_timestamp(),updated_at=clock_timestamp()
           WHERE (scope_id,root_id,file_id)=(%s,%s,%s)""",
        key,
    )

"""Private input objects. Only selected immutable versions are visible to a turn."""

import base64
from hashlib import sha256
from io import BytesIO
import os
from typing import Literal
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image
from pydantic import Field

from app.checkpoints import Store, Blocked as ObjectError
from app.identity import Rejected
from app.storage import scoped
from contracts.models import Blocked
from contracts.tasks import Id, Version, Wire


class Upload(Wire):
    resource_id: Id
    version: Version
    draft_id: Id | None = None
    name: str = Field(min_length=1, max_length=160)
    mime: Literal["text/plain", "text/markdown", "image/png", "image/jpeg"]
    content: str = Field(max_length=5592408)


def store():
    try:
        endpoint, bucket, access, secret = (
            os.environ["AET_FILES_" + name]
            for name in ("ENDPOINT", "BUCKET", "ACCESS_KEY", "SECRET_KEY")
        )
        if not all((endpoint, bucket, access, secret)):
            raise KeyError
    except KeyError:
        raise Rejected(
            503, "storage_unavailable", "请联系部署方配置附件对象存储。"
        ) from None
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        config=Config(
            proxies={},
            connect_timeout=3,
            read_timeout=10,
            retries={"max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )
    return Store(client, bucket)


def validate(body, images):
    if body.mime.startswith("image/") and not images:
        raise Rejected(
            409,
            "unsupported_image",
            "此版本绑定的模型不支持图像。请更换目标或移除图像。",
        )
    if (
        not body.name.strip()
        or body.name in (".", "..")
        or any(c in "/\\:" or ord(c) < 32 for c in body.name)
    ):
        raise Rejected(422, "invalid_filename", "请只提供文件名。")
    try:
        raw = base64.b64decode(body.content, validate=True)
        if len(raw) > 4194304:
            raise ValueError
        if body.mime.startswith("text/"):
            text = raw.decode("utf-8")
            if len(text) > 1000000 or "\0" in text:
                raise ValueError
        else:
            with Image.open(BytesIO(raw), formats=["JPEG", "PNG"]) as im:
                if (
                    im.get_format_mimetype() != body.mime
                    or im.width * im.height > 16000000
                    or getattr(im, "n_frames", 1) != 1
                ):
                    raise ValueError
                im.verify()
            with Image.open(BytesIO(raw), formats=["JPEG", "PNG"]) as im:
                im.load()
        return raw
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise Rejected(
            422, "invalid_attachment", "文件内容、编码、大小或格式不符合要求。"
        ) from None


def put(data):
    storage = store()
    key = "inputs/v1/" + uuid4().hex
    digest = sha256(data).digest()
    try:
        storage.put(key, data)
        storage.get(key, digest.hex(), len(data))
    except ObjectError:
        discard(storage, key)
        raise Rejected(
            503, "storage_unavailable", "附件未完整保存，请稍后重试。"
        ) from None
    return storage, key, digest


def discard(storage, key):
    try:
        storage.client.delete_object(Bucket=storage.bucket, Key=key)
    except (BotoCoreError, ClientError, OSError):
        return False
    return True


def pending_disposal(db, sid):
    if not db.execute("SELECT to_regclass('input_disposal') IS NOT NULL").fetchone()[0]:
        return []
    db.execute(
        """DELETE FROM input_draft WHERE scope_id=%s AND root_id IS NULL
           AND created_at < clock_timestamp()-interval '24 hours'""",
        (sid,),
    )
    return [
        key
        for (key,) in db.execute(
            "SELECT object_key FROM input_disposal WHERE scope_id=%s ORDER BY queued_at",
            (sid,),
        )
    ]


def collect(connect, scope, keys):
    if not keys:
        return
    try:
        storage = store()
    except Rejected:
        return
    deleted = []
    for key in keys:
        if not discard(storage, key):
            break
        deleted.append(key)
    if deleted:
        with connect("TASK_DATABASE_URL") as db, scoped(db, scope):
            db.execute(
                "DELETE FROM input_disposal WHERE scope_id=%s AND object_key=ANY(%s)",
                (scope.scope_id, deleted),
            )


def draft(db, sid, selection, lock=False):
    args = (sid, int(selection.draft_id), int(selection.resource_id), selection.version)
    row = db.execute(
        """SELECT draft_id FROM input_draft WHERE scope_id=%s AND draft_id=%s
        AND resource_id=%s AND version=%s AND root_id IS NULL AND created_at>clock_timestamp()-interval '24 hours'"""
        + (" FOR UPDATE" if lock else ""),
        args,
    ).fetchone()
    if not row:
        raise Rejected(
            409,
            "draft_unavailable",
            "附件草稿已使用、已过期或属于其他目标，请重新附文件。",
        )
    return row[0]


def register(db, sid, body, key, digest, size):
    if body.draft_id:
        did = draft(db, sid, body, True)
    else:
        did = db.execute(
            "INSERT INTO input_draft(scope_id,resource_id,version) VALUES(%s,%s,%s) RETURNING draft_id",
            (sid, int(body.resource_id), body.version),
        ).fetchone()[0]
    fid, version = db.execute(
        """INSERT INTO input_file(scope_id,draft_id,name,mime,object_key,digest,size_bytes)
        VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING file_id,version""",
        (sid, did, body.name, body.mime, key, digest, size),
    ).fetchone()
    return dict(
        draft_id=str(did),
        file_id=str(fid),
        version=version,
        name=body.name,
        mime=body.mime,
    )


def check(db, sid, selection, images):
    did = draft(db, sid, selection)
    existing = {
        (str(key), version): mime
        for key, version, mime in db.execute(
            "SELECT file_id,version,mime FROM input_file WHERE scope_id=%s AND draft_id=%s",
            (sid, did),
        )
    }
    for ref in selection.attachments:
        mime = existing.get((ref.file_id, ref.version))
        if not mime:
            raise Rejected(409, "invalid_attachment", "附件版本不存在，请重新附文件。")
        if mime.startswith("image/") and not images:
            raise Rejected(
                409, "unsupported_image", "当前绑定不支持图像，请更换目标或移除图像。"
            )


def bind(db, sid, body, root_id):
    did = draft(db, sid, body, True)
    for pos, ref in enumerate(body.attachments, 1):
        count = db.execute(
            """UPDATE input_file SET ordinal=%s WHERE scope_id=%s AND draft_id=%s AND file_id=%s
                AND version=%s AND ordinal IS NULL""",
            (pos, sid, did, int(ref.file_id), ref.version),
        ).rowcount
        if not count:
            raise Rejected(409, "invalid_attachment", "请核对附件版本。")
    db.execute(
        "DELETE FROM input_file WHERE scope_id=%s AND draft_id=%s AND ordinal IS NULL",
        (sid, did),
    )
    db.execute(
        "UPDATE input_draft SET root_id=%s,revision_no=1 WHERE scope_id=%s AND draft_id=%s",
        (root_id, sid, did),
    )


def references(db, msg):
    return db.execute(
        """SELECT name,mime,object_key,digest,size_bytes FROM input_file f
        JOIN input_draft d USING(scope_id,draft_id)
        WHERE scope_id=%s AND root_id=%s AND revision_no=coalesce((
            SELECT source_revision FROM revision_input_source r
            WHERE (r.scope_id,r.root_id,r.revision_no)=(d.scope_id,d.root_id,%s)
        ),%s) AND resource_id=%s AND d.version=%s
          AND ordinal IS NOT NULL ORDER BY ordinal""",
        (
            int(msg.scope_id),
            int(msg.root_id),
            msg.revision_no,
            msg.revision_no,
            int(msg.resource_id),
            msg.version,
        ),
    ).fetchall()


def materialize(rows):
    images, documents = [], []
    try:
        storage = store()
        for name, mime, key, digest, size in rows:
            data = storage.get(key, digest.hex(), size)
            if mime.startswith("image/"):
                images.append(
                    "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")
                )
            else:
                documents.append((name, data.decode("utf-8")))
    except (ObjectError, Rejected, UnicodeError):
        raise Blocked("binding_invalid") from None
    return dict(images=tuple(images), documents=tuple(documents))

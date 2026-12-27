import base64
import struct
import zlib

from psycopg import Connection

from app.identity import Identity, Rejected

SIDE = 96


def chunk(kind: bytes, payload: bytes) -> bytes:
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))


def upload(db: Connection, user: Identity, rgba: str) -> None:
    try:
        pixels = base64.b64decode(rgba, validate=True)
    except ValueError:
        pixels = b""
    stride = 4 * SIDE
    if len(pixels) != stride * SIDE:
        raise Rejected(422, "invalid_avatar", "请选择有效的头像图片。")
    rows = b"".join(b"\0" + pixels[i:i + stride] for i in range(0, len(pixels), stride))
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", SIDE, SIDE, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    db.execute(
        """
        INSERT INTO member_avatar(org_id,principal_id,png) VALUES (%s,%s,%s)
        ON CONFLICT (org_id,principal_id) DO UPDATE SET png=excluded.png
        """,
        (user.scope.org_id, user.scope.principal_id, png),
    )

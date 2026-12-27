import hashlib
import sys
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "P1-16"))

import lab
from lab import client


@contextmanager
def environment(name):
    lab.OUT = HERE / ".runtime"
    with lab.environment(name) as (url, db, key, emit):
        emit("sources", sha256_lf={
            path.relative_to(lab.ROOT).as_posix(): hashlib.sha256(
                path.read_bytes().replace(b"\r\n", b"\n")
            ).hexdigest()
            for directory in [HERE, lab.ROOT / "app/spaces", lab.ROOT / "app/members"]
            for path in sorted(directory.glob("*.py"))
        })
        yield url, db, key, emit


def call(session, path, body=None, status=200, *, method=None, code=None, headers=None):
    response = session.request(
        method or ("GET" if body is None else "POST"), path, json=body, headers=headers
    )
    assert response.status_code == status, (path, response.status_code, response.headers["x-request-id"])
    if status == 204:
        return
    data = response.json()
    if code:
        assert data["error"]["code"] == code, (path, data["error"]["code"])
    return data

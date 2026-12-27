"""Exercise real file publication, version conflict, authorization and object disposal."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/P2-05/images")]
import session as chat
from bindings import request

from app.models.broker import Broker
from app.models.gateway import Gateway

lab = chat.lab
emit = lab.emit


@contextmanager
def environment():
    with lab.fixture() as state:
        target = {
            "id": lab.TARGET,
            "label": "本地验证",
            "base": state.model.base,
            "image_models": ["chat-vision"],
        }
        with (
            patch.dict(
                os.environ,
                AET_FILES_ENDPOINT=os.environ["TEST_URL"],
                AET_FILES_BUCKET=os.environ["TEST_P112_BUCKET"],
                AET_FILES_ACCESS_KEY=os.environ["RUSTFS_ACCESS_KEY"],
                AET_FILES_SECRET_KEY=os.environ["RUSTFS_SECRET_KEY"],
                AET_MODEL_TARGETS=json.dumps([target]),
            ),
            patch.object(lab.Handler, "chat", lab.original_chat),
        ):
            state.gateway = Gateway(Broker("live", []))
            yield state


def versions(state):
    user = state.user
    target, model = chat.active(state, "chat", True)

    def reply(self, generation, _text, _call, stream):
        assert self.authorized()
        lab.original_chat(self, generation, chat.ANSWER, None, stream)

    with patch.object(lab.Handler, "chat", reply):
        first = chat.run(state, chat.command(user, chat.attach(user, target)))
        second = chat.run(state, chat.command(user, target | {"mode": "chat"}))
    root = first["root_id"]
    other = second["root_id"]
    items = request(user, "files?root_id=" + root)["items"]
    assert len(items) == 2 and not request(user, "files?root_id=" + other)["items"]
    (image,) = [f for f in items if f["mime"] == "image/png"]
    (doc,) = [f for f in items if f["mime"] == "text/plain"]
    base = "files/" + root
    photo = base + "/" + image["file_id"]
    path = base + "/" + doc["file_id"]
    assert request(user, path)["versions"][0]["recipients"]
    assert user.get(photo + "/1/preview").status_code == 415
    assert user.get(photo + "/1/download").content.startswith(b"\x89PNG")
    assert user.get(path + "/1/preview").text == chat.TEXT
    assert user.get(path + "/1/download").text == chat.TEXT
    request(user, photo, {"expected_version": 1, "text": "误改"}, 422)
    with lab.dual.web["client"](state.url) as outsider:
        request(outsider, "auth/register", lab.integration.credentials("outsider"), 201)
        assert not request(outsider, "files")["items"]
        for suffix in ("", "/1/preview", "/1/download"):
            request(outsider, path + suffix, status=404)
            request(user, f"files/{other}/{doc['file_id']}" + suffix, status=404)
        request(outsider, path, {"expected_version": 1, "text": "越权"}, 404)
    emit("isolation", scope=True, root=True, mime=True, recipients=True)

    def update(text):
        result = user.post(path, json={"text": text, "expected_version": 1})
        return result.status_code, result.json()

    with ThreadPoolExecutor(2) as pool:
        saved, conflict = sorted(
            pool.map(update, ("正文", "附表")), key=lambda item: item[0]
        )
    assert saved[0] == 200 and saved[1]["version"] == 2
    assert conflict[0] == 409 and conflict[1]["error"]["code"] == "file_conflict"
    assert conflict[1]["version"] == 3 and conflict[1]["latest_version"] == 2
    assert {user.get(f"{path}/{v}/preview").text for v in (2, 3)} == {"正文", "附表"}
    detail = request(user, path)
    assert detail["version"] == 2 and detail["conflicts"] == 1
    merged = request(
        user, path, {"expected_version": 2, "merge_version": 3, "text": "正文\n附表"}
    )
    assert merged["version"] == 4 and merged["status"] == "published"
    assert user.get(path + "/4/download").text == "正文\n附表"
    updated = request(user, path)
    assert updated["versions"][1]["merged_into"] == 4 and updated["conflicts"] == 0
    assert user.delete(path + "?expected_version=2").status_code == 409
    assert user.delete(path + "?expected_version=4").status_code == 204
    assert request(user, path)["deleted"]
    assert user.get(path + "/1/download").text == chat.TEXT
    request(user, path, {"expected_version": 4, "text": "删除后再写"}, 409)
    emit("race", published=1, conflicts=1, merged=4, tombstone_preserved=True)

    record = {"name": "边界.md", "mime": "text/markdown", "text": "一" * 1_000_000}
    for invalid in (
        {"name": "../test"},
        {"mime": "image/png"},
        {"text": record["text"] + "x"},
        {"text": "\0"},
    ):
        request(user, base, record | invalid, 422)
    big = request(user, base, record, 201)
    target = base + "/" + big["file_id"] + "/1"
    times = []
    for _ in range(5):
        start = perf_counter()
        preview = user.get(target + "/preview").raise_for_status()
        times.append(round((perf_counter() - start) * 1000, 2))
        assert (
            len(preview.content) == 65535 and preview.headers["X-Truncated"] == "true"
        )
        assert preview.content.decode() == "一" * 21845
    assert user.get(target + "/download").content == record["text"].encode()
    unrelated = request(user, "files/" + other, record | {"text": "其他根"}, 201)
    assert {i["root_id"] for i in request(user, "files")["items"]} == {root, other}
    emit(
        "limit",
        chars=1_000_000,
        bytes=3_000_000,
        preview=65535,
        times_ms=times,
        median_ms=median(times),
    )

    former = {
        k
        for (k,) in state.admin.execute(
            "SELECT object_key FROM work_version WHERE root_id=%s", (int(root),)
        )
    }
    assert len(former) == 6
    assert user.delete("conversations/" + first["conversation_id"]).status_code == 204
    for uri in (path, path + "/1/download", path + "/3/preview", target + "/download"):
        request(user, uri, status=404)
    storage = state.store
    left = storage.client.list_objects_v2(Bucket=storage.bucket, Prefix="inputs/v1/")
    assert former.isdisjoint(row["Key"] for row in left.get("Contents", []))
    assert state.admin.execute("SELECT count(*) FROM input_disposal").fetchone() == (0,)
    assert {i["root_id"] for i in request(user, "files")["items"]} == {other}
    emit("purge", removed=len(former), other_root_preserved=True)
    reference = f"files/{other}/{unrelated['file_id']}"
    assert user.get(reference + "/1/download").text == "其他根"
    request(user, "models/" + model["id"] + "/disable", {"version": model["version"]})
    assert not request(user, "files")["items"]
    for suffix in ("", "/1/preview", "/1/download"):
        request(user, reference + suffix, status=404)
    emit("revoked", catalog=[], history=404, preview=404, download=404)


if __name__ == "__main__":
    with environment() as state:
        versions(state)
    emit("PASS")

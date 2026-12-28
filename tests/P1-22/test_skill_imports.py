"""Standalone skill imports through the settings API, with no external I/O."""

import base64
import json
import stat
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api import skill_imports
from app.identity import Rejected
from app.skills.archives import read_page
from app.tools import capabilities

MARKDOWN = """---
name: sample
description: >-
  Write a report
  with citations.
metadata:
  author: example
---
# Instructions
Use only trusted references.
"""
PATH = "nested/skill one/SKILL.md"
SHA = "a" * 40
SOURCE = {"repository": "owner/repo", "commit": SHA, "path": PATH}


def archive(*files):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as package:
        for path, text in files:
            package.writestr(path, text)
    return {"content": base64.b64encode(stream.getvalue()).decode()}


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.state.packages = []
    app.state.archives = {}
    app.state.in_transaction = False

    @contextmanager
    def account(request):
        if "authorization" not in request.headers:
            raise Rejected(401, "login_required", "请登录")
        pending = []
        app.state.in_transaction = True
        try:
            yield pending, "current-user"
            app.state.packages.extend(pending)
        finally:
            app.state.in_transaction = False

    def install(db, scope, manifest, content):
        if content:
            assert sha256(content).hexdigest() == manifest.skills[0].archive.digest
            app.state.archives[manifest.name] = content
        assert scope == "current-user"
        db.append(manifest)
        return {"package_id": "42", "revision": 3}

    def publish(db, scope, package_id, revision):
        assert (scope, package_id, revision) == ("current-user", 42, 3)
        return db[-1].metadata() | {"active_version": 1}

    @app.exception_handler(Rejected)
    async def rejected(request, exc):
        return JSONResponse({"code": exc.code}, exc.status)

    async def blocked(self, request):
        pytest.fail(f"Unexpected request to {request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)
    monkeypatch.setattr(capabilities, "install", install)
    monkeypatch.setattr(capabilities, "publish", publish)
    app.include_router(skill_imports.routes(account))
    with TestClient(app, headers={"authorization": "signed-in"}) as session:
        yield session


def test_preview_multiple_and_install_selected_skill(client):
    source = archive(
        (PATH, MARKDOWN), ("SKILL.md", MARKDOWN.replace("sample", "other")),
        ("nested/skill one/script.py", "raise RuntimeError()"),
    )
    response = client.post("/skills/preview", json=source)
    assert response.status_code == 200
    first, second = response.json()["skills"]
    assert first["name"] == "other"
    assert first["files"] == ["SKILL.md"]
    assert second["name"] == "sample" and second["path"] == PATH
    assert second["description"] == "Write a report with citations."
    assert second["files"] == ["SKILL.md", "script.py"]
    assert second["size"] == len(MARKDOWN) + len("raise RuntimeError()")
    assert not client.app.state.packages
    selection = {"path": PATH, "fingerprint": second["fingerprint"], "load": "preload"}
    for changed in [archive((PATH, MARKDOWN + "changed")), archive(("SKILL.md", MARKDOWN))]:
        assert client.post("/skills/install", json=changed | selection).status_code == 409
    assert not client.app.state.packages
    result = client.post("/skills/install", json=source | selection)
    assert result.status_code == 201
    assert result.json()["active_version"] == 1
    package, = client.app.state.packages
    assert package.name == "sample" and not package.tools and not package.endpoint
    skill, = package.skills
    assert skill.text == "# Instructions\nUse only trusted references."
    assert skill.load == "preload"


def raw_archive(*files):
    return base64.b64decode(archive(*files)["content"])


def picks(skills):
    return [{"path": item["path"], "fingerprint": item["fingerprint"]} for item in skills]


def test_nested_skills_round_trip_and_script_integrity(client):
    mode = ZipInfo("tool/scripts/run.sh")
    mode.external_attr = (stat.S_IFREG | 0o755) << 16

    def source(code):
        inner = raw_archive(("tool/SKILL.md", MARKDOWN), (mode, code), ("tool/assets/icon", b"\x00\xff"),
                            ("tool/references/指南.txt", "说明" * 3000), ("tool/empty/", b""))
        other = raw_archive(("SKILL.md", MARKDOWN.replace("sample", "other")))
        return archive(("group/a.zip", inner), ("more/z/b.ZIP", raw_archive(("leaf/x.zip", other))))

    body = source("exit 8")
    skills = client.post("/skills/preview", json=body).json()["skills"]
    assert [item["path"] for item in skills] == [
        "group/a.zip!/tool/SKILL.md", "more/z/b.ZIP!/leaf/x.zip!/SKILL.md",
    ]
    selections = {"selections": picks(skills)}
    stale = client.post("/skills/install", json=source("exit 9") | selections)
    assert stale.status_code == 409 and not client.app.state.packages
    response = client.post("/skills/install", json=body | selections)
    assert response.status_code == 201
    assert {item["name"] for item in response.json()["packages"]} == {"sample", "other"}
    data = client.app.state.archives["sample"]
    with ZipFile(BytesIO(data)) as package:
        assert package.read("SKILL.md") == MARKDOWN.encode()
        assert package.read("assets/icon") == b"\x00\xff"
        assert package.read("scripts/run.sh") == b"exit 8"
        assert package.getinfo("scripts/run.sh").external_attr >> 16 & 0o111
        assert package.getinfo("empty/").is_dir()
    assert read_page(data, {})["files"] == skills[0]["files"]
    assert read_page(data, {"path": "assets/icon"})["encoding"] == "base64"
    path = "references/指南.txt"
    page = read_page(data, {"path": path})
    rest = read_page(data, {"path": path, "offset": page["next_offset"]})
    assert page["content"] + rest["content"] == "说明" * 3000
    assert read_page(data, {"path": "../secret"})["error"] == "file_not_found"


def test_batch_rejects_duplicates_and_rolls_back_late_failure(client, monkeypatch):
    body = archive((PATH, MARKDOWN), ("SKILL.md", MARKDOWN))
    skills = client.post("/skills/preview", json=body).json()["skills"]
    assert client.post("/skills/install", json=body | {"selections": picks(skills)}).status_code == 409
    assert not client.app.state.packages
    original = capabilities.publish

    def fail_second(db, *args):
        if len(db) > 1:
            raise Rejected(409, "package_changed", "请重试")
        return original(db, *args)

    monkeypatch.setattr(capabilities, "publish", fail_second)
    body = archive((PATH, MARKDOWN), ("SKILL.md", MARKDOWN.replace("sample", "other")))
    skills = client.post("/skills/preview", json=body).json()["skills"]
    assert client.post("/skills/install", json=body | {"selections": picks(skills)}).status_code == 409
    assert not client.app.state.packages


def test_reject_nested_traversal_and_global_budgets(client):
    deep = raw_archive(("SKILL.md", MARKDOWN))
    for _ in range(3):
        deep = raw_archive(("more.zip", deep))
    for data in [
        deep,
        raw_archive(("SKILL.md", MARKDOWN), ("scripts/../escape", b"")),
        raw_archive(("SKILL.md", MARKDOWN), ("a", "file"), ("a/b", "another")),
        raw_archive(("SKILL.md", MARKDOWN), ("large", b"0" * (32 * 1024 * 1024))),
        raw_archive(*[(f"{i}/SKILL.md", MARKDOWN) for i in range(32)]),
    ]:
        source = archive(("first/SKILL.md", MARKDOWN), ("group/a.zip", data))
        assert client.post("/skills/preview", json=source).status_code == 422
    assert client.post("/skills/preview", json=archive(("manifest.json", "{}"))).status_code == 422


def test_publish_failure_rolls_back_install(client, monkeypatch):
    def fail(*args):
        raise Rejected(409, "package_changed", "请重试")

    monkeypatch.setattr(capabilities, "publish", fail)
    source = archive((PATH, MARKDOWN))
    fingerprint = client.post("/skills/preview", json=source).json()["skills"][0]["fingerprint"]
    body = source | {"path": PATH, "fingerprint": fingerprint}
    assert client.post("/skills/install", json=body).status_code == 409
    assert not client.app.state.packages


@pytest.mark.parametrize("path", ["../outside", "/absolute", r"..\outside", "C:/absolute", "skill.md"])
def test_refuse_unsafe_or_ambiguous_zip_entries(client, path):
    body = archive(("SKILL.md", MARKDOWN), (path, "unread"))
    assert client.post("/skills/preview", json=body).status_code == 422


def test_refuse_zip_symlink(client):
    entry = ZipInfo("SKILL.md")
    entry.external_attr = stat.S_IFLNK << 16
    assert client.post("/skills/preview", json=archive((entry, MARKDOWN))).status_code == 422


@pytest.mark.parametrize("text", [
    "missing front matter", MARKDOWN.replace("sample", "../outside"), MARKDOWN + "a" * 140000,
    MARKDOWN.replace("sample", "!!python/object:foo {}"),
    MARKDOWN.replace("sample", "first\nname: second"),
    MARKDOWN.replace("example", "!!timestamp invalid"),
    MARKDOWN.replace(">-", '"\\uD800"').replace("  Write a report\n  with citations.\n", ""),
    MARKDOWN.replace("example", "&nested [*nested]"),
    MARKDOWN.replace("example", "[" * 100 + "]" * 100),
])
def test_refuse_invalid_skills(client, text):
    assert client.post("/skills/preview", json=archive((PATH, text))).status_code == 422


def test_github_preview_and_install_on_pinned_commit(client, monkeypatch):
    calls = []

    async def github(self, request):
        assert not client.app.state.in_transaction and "authorization" not in request.headers
        calls.append(str(request.url))
        if request.url.path.endswith("/commits/HEAD"):
            assert request.headers["accept"] == "application/vnd.github.sha"
            return httpx.Response(200, stream=httpx.ByteStream(SHA.encode()))
        if request.url.host == "api.github.com":
            tree = {
                "sha": "b" * 40, "truncated": False,
                "tree": [
                    {"path": PATH, "type": "blob", "mode": "100644"},
                    {"path": "link/SKILL.md", "type": "blob", "mode": "120000"},
                    {"path": "README.md", "type": "blob", "mode": "100644"},
                ],
            }
            return httpx.Response(200, stream=httpx.ByteStream(json.dumps(tree).encode()))
        return httpx.Response(200, stream=httpx.ByteStream(MARKDOWN.encode()))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", github)
    tree = client.post("/skills/repository", json={"repository": "https://github.com/owner/repo"})
    assert tree.json() == {"repository": "owner/repo", "commit": SHA, "paths": [PATH]}
    skill, = client.post("/skills/preview", json=SOURCE).json()["skills"]
    result = client.post("/skills/install", json=SOURCE | {"fingerprint": skill["fingerprint"]})
    assert result.status_code == 201
    assert result.json()["skills"][0]["load"] == "lazy"
    assert result.json()["skill_source"] == SOURCE
    assert calls == [
        "https://api.github.com/repos/owner/repo/commits/HEAD",
        f"https://api.github.com/repos/owner/repo/git/trees/{SHA}?recursive=1",
        *[f"https://raw.githubusercontent.com/owner/repo/{SHA}/nested/skill%20one/SKILL.md"] * 2,
    ]


def test_authenticate_and_validate_before_network(client):
    for body in [
        {"repository": "https://token@github.com/owner/repo"},
        {"repository": "https://evil.example/owner/repo"},
        {"repository": "owner/repo", "ref": "../other"},
    ]:
        assert client.post("/skills/repository", json=body).status_code == 422
    for body in [{"commit": "main"}, {"path": "../SKILL.md"}, {"content": "bad"}]:
        assert client.post("/skills/preview", json=SOURCE | body).status_code == 422
    del client.headers["authorization"]
    assert client.post("/skills/repository", json={"repository": "owner/repo"}).status_code == 401
    assert client.post("/skills/preview", json=SOURCE).status_code == 401
    assert client.post("/skills/install", json=SOURCE | {"fingerprint": "a" * 64}).status_code == 401


@pytest.mark.parametrize("status", [302, 200])
def test_reject_redirects_and_oversized_downloads(client, monkeypatch, status):
    async def github(self, request):
        assert request.url.host == "raw.githubusercontent.com"
        return httpx.Response(
            status, headers={"location": "https://example.org/"}, stream=httpx.ByteStream(b"x" * 140000),
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", github)
    response = client.post("/skills/preview", json=SOURCE)
    assert response.status_code == 422
    assert response.json()["code"] == ("github_unavailable" if status == 302 else "source_too_large")

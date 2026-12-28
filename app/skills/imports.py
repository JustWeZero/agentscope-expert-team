"""Read SKILL.md documents without extracting archives or loading supporting files."""

import asyncio
import base64
import json
import re
import stat
import zlib
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

import httpx
import yaml

from app.identity import Rejected
from app.skills.packages import Skill

ZIP_BYTES = 4 * 1024 * 1024
DOCUMENT_BYTES = 128 * 1024
COMMIT = r"^[0-9a-f]{40}$"


@dataclass(frozen=True)
class Document:
    path: str
    fingerprint: str
    skill: Skill

    def preview(self) -> dict:
        return {
            "path": self.path, "fingerprint": self.fingerprint,
            "name": self.skill.name, "description": self.skill.description,
        }


class _HeaderLoader(yaml.SafeLoader):
    depth = 0

    def compose_node(self, parent, index):
        if self.depth >= 12 or self.check_event(yaml.AliasEvent) or self.peek_event().tag:
            raise yaml.YAMLError("unsupported nesting, alias or tag")
        self.depth += 1
        node = super().compose_node(parent, index)
        self.depth -= 1
        return node

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise yaml.YAMLError("duplicate field")
        return mapping


def _document(path: str, raw: bytes) -> Document:
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
        start, _, rest = text.partition("\n")
        end = re.search(r"^---[ \t]*$", rest, re.MULTILINE)
        if start.rstrip() != "---" or not end or end.start() > 8192 or "\0" in text:
            raise ValueError
        header = yaml.load(rest[:end.start()], Loader=_HeaderLoader)
        if not isinstance(header, dict):
            raise TypeError
        skill = Skill(
            name=header["name"], description=header["description"], text=rest[end.end():].strip(),
        )
        if len(skill.name) > 60 or not skill.description.strip() or "\0" in skill.description:
            raise ValueError
        skill.fingerprint()
    except (ValueError, TypeError, KeyError, yaml.YAMLError, OverflowError):
        raise Rejected(
            422, "invalid_skill",
            "请检查 SKILL.md 的 YAML 头和正文。名称限 60 个英文字母、数字、下划线或短横线，"
            "描述限 512 字，正文限 32768 字。",
        ) from None
    return Document(path, sha256(raw).hexdigest(), skill)


def _safe_path(path: str) -> bool:
    return (
        isinstance(path, str) and len(path) <= 1024 and path.isprintable()
        and "\\" not in path and ":" not in path
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _skill_path(path: str) -> bool:
    return _safe_path(path) and path.rsplit("/", 1)[-1] == "SKILL.md"


def archive_documents(content: str) -> list[Document]:
    try:
        raw = base64.b64decode(content, validate=True)
        if len(raw) > ZIP_BYTES:
            raise ValueError
        with ZipFile(BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > 2048 or sum(e.file_size for e in entries) > 32 * 1024 * 1024:
                raise ValueError
            seen = set()
            documents = []
            for entry in entries:
                path = entry.orig_filename.removesuffix("/")
                if (
                    not _safe_path(path) or path.casefold() in seen
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                ):
                    raise ValueError
                seen.add(path.casefold())
                if not entry.is_dir() and _skill_path(path):
                    if entry.file_size > DOCUMENT_BYTES or len(documents) >= 32:
                        raise ValueError
                    with archive.open(entry) as source:
                        documents.append(_document(path, source.read(DOCUMENT_BYTES + 1)))
            if not documents:
                raise ValueError
            return sorted(documents, key=lambda doc: doc.path)
    except (ValueError, BadZipFile, RuntimeError, zlib.error, EOFError):
        raise Rejected(
            422, "invalid_skill_archive", "请上传含 SKILL.md 的安全 ZIP 文件，最多 4 MiB、32 个技能。",
        ) from None


def repository_name(value: str) -> str:
    name = value.removeprefix("https://github.com/").removesuffix("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", name) or not _safe_path(name):
        raise ValueError("invalid GitHub repository")
    return name


async def _github(url: str, limit: int, accept: str = "*/*") -> bytes:
    try:
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
            client.stream("GET", url, headers={"Accept-Encoding": "identity", "Accept": accept}) as response,
        ):
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_raw():
                if len(body) + len(chunk) > limit:
                    raise Rejected(422, "source_too_large", "GitHub 仓库目录或技能文件过大。")
                body.extend(chunk)
            return bytes(body)
    except (TimeoutError, httpx.HTTPError):
        raise Rejected(
            422, "github_unavailable", "无法读取 GitHub 内容。请核对公开仓库、分支和路径，或稍后重试。",
        ) from None


async def repository_tree(repository: str, ref: str | None) -> dict:
    ref = ref or "HEAD"
    if not _safe_path(ref) or not re.fullmatch(r"[A-Za-z0-9_./-]+", ref):
        raise Rejected(422, "invalid_ref", "请检查 GitHub 分支、标签或提交号。")
    root = f"https://api.github.com/repos/{repository}"
    try:
        async with asyncio.timeout(12):
            sha = await _github(f"{root}/commits/{quote(ref, safe='')}", 64, "application/vnd.github.sha")
            commit = sha.decode("ascii").strip()
            if not re.fullmatch(COMMIT, commit):
                raise ValueError
            raw = await _github(f"{root}/git/trees/{commit}?recursive=1", ZIP_BYTES)
        result = json.loads(raw)
        if result["truncated"]:
            raise ValueError
        paths = sorted(
            entry["path"] for entry in result["tree"]
            if entry["type"] == "blob" and entry["mode"] in {"100644", "100755"}
            and _skill_path(entry["path"])
        )
    except (ValueError, TypeError, KeyError, RecursionError, TimeoutError):
        raise Rejected(422, "invalid_tree", "无法读取完整的 GitHub 仓库目录。") from None
    return {"repository": repository, "commit": commit, "paths": paths}


async def repository_document(repository: str, commit: str, path: str) -> Document:
    if not _skill_path(path):
        raise Rejected(422, "invalid_skill_path", "请选择仓库中的 SKILL.md 文件。")
    url = f"https://raw.githubusercontent.com/{repository}/{commit}/{quote(path)}"
    return _document(path, await _github(url, DOCUMENT_BYTES))

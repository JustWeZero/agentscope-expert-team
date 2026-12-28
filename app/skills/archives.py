"""Partition a bounded ZIP tree into self-contained Skill directories in memory."""

import base64
import stat
import zlib
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from app.identity import Rejected
from app.skills.packages import ArchiveInfo

ZIP_BYTES = 4 * 1024 * 1024
DOCUMENT_BYTES = 128 * 1024
MAX_SKILLS = 32


@dataclass(frozen=True)
class Directory:
    path: str
    markdown: bytes
    content: bytes
    paths: list[str]
    info: ArchiveInfo


@dataclass
class _Budget:
    entries: int = 2048
    expanded: int = 32 * 1024 * 1024
    skills: int = MAX_SKILLS
    archives: int = 65


def safe_path(path: str) -> bool:
    return (
        isinstance(path, str) and len(path) <= 1024 and path.isprintable()
        and "\\" not in path and ":" not in path
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _validate(entries, budget):
    budget.entries -= len(entries)
    budget.expanded -= sum(entry.file_size for entry in entries)
    if budget.entries < 0 or budget.expanded < 0:
        raise ValueError
    seen, files, directories = set(), set(), set()
    for entry in entries:
        path = entry.orig_filename.removesuffix("/")
        key = path.casefold()
        if (
            not safe_path(path) or path.count("/") > 64 or "!/" in path or key in seen
            or any(part.endswith((" ", ".")) for part in path.split("/"))
            or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG)
            or entry.flag_bits & 1 or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or entry.is_dir() and entry.file_size
        ):
            raise ValueError
        seen.add(key)
        (directories if entry.is_dir() else files).add(key)
        directories.update(str(parent) for parent in PurePosixPath(key).parents)
    if files & directories:
        raise ValueError


def _pack(path, files):
    buffer = BytesIO()
    paths = []
    size = 0
    with ZipFile(buffer, "w") as archive:
        for name, (mode, data) in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            if name.endswith("/"):
                entry.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
            else:
                entry.external_attr = (stat.S_IFREG | (0o755 if mode & 0o111 else 0o644)) << 16
                paths.append(name)
                size += len(data)
            archive.writestr(entry, data, compress_type=ZIP_DEFLATED)
    content = buffer.getvalue()
    info = ArchiveInfo(digest=sha256(content).hexdigest(), files=len(paths), size=size)
    return Directory(path, files["SKILL.md"][1], content, paths, info)


def _scan(raw, prefix, depth, budget):
    budget.archives -= 1
    if depth > 3 or budget.archives < 0:
        raise ValueError
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        _validate(entries, budget)
        roots = {
            entry.filename.removesuffix("SKILL.md"): {} for entry in entries
            if entry.filename.split("/")[-1] == "SKILL.md"
        }
        budget.skills -= len(roots)
        if budget.skills < 0:
            raise ValueError
        for entry in entries:
            name = entry.filename
            root = max((key for key in roots if name.startswith(key)), key=len, default=None)
            nested = name.lower().endswith(".zip")
            if root == name or (root is None and not nested):
                continue
            if root is not None and name == root + "SKILL.md" and entry.file_size > DOCUMENT_BYTES:
                raise ValueError
            data = archive.read(entry)
            if len(data) != entry.file_size:
                raise ValueError
            if nested:
                children = list(_scan(data, prefix + name + "!/", depth + 1, budget))
                if children:
                    yield from children
                    continue
            if root is not None:
                roots[root][name[len(root):]] = (entry.external_attr >> 16, data)
        for root, files in roots.items():
            path = prefix + root + "SKILL.md"
            if len(path) > 1024:
                raise ValueError
            yield _pack(path, files)


def read_page(content: bytes, arguments: dict) -> dict:
    """List paths or read a page from an installed, normalized archive without extracting it."""
    offset = arguments.get("offset", 0)
    if type(offset) is not int or offset < 0 or set(arguments) - {"offset", "path"}:
        return {"error": "invalid_arguments"}
    with ZipFile(BytesIO(content)) as archive:
        if "path" not in arguments:
            paths = [name for name in archive.namelist() if not name.endswith("/")]
            result = {"files": []}
            length = 0
            for path in paths[offset:]:
                length += len(path.encode())
                if length > 4096:
                    break
                result["files"].append(path)
            end = offset + len(result["files"])
            total = len(paths)
        else:
            path = arguments["path"]
            if not safe_path(path) or path not in archive.namelist():
                return {"error": "file_not_found"}
            data = archive.read(path)
            try:
                text = data.decode()
                if "\0" in text:
                    raise ValueError
                result = {"path": path, "encoding": "utf-8", "content": text[offset:offset + 4096]}
                end, total = offset + 4096, len(text)
            except ValueError:
                chunk = base64.b64encode(data[offset:offset + 3072]).decode()
                result = {"path": path, "encoding": "base64", "content": chunk}
                end, total = offset + 3072, len(data)
    if end < total:
        result["next_offset"] = end
    return result


def directories(content: str) -> list[Directory]:
    try:
        raw = base64.b64decode(content, validate=True)
        if len(raw) > ZIP_BYTES:
            raise ValueError
        result = sorted(_scan(raw, "", 0, _Budget()), key=lambda directory: directory.path)
        if not result:
            raise Rejected(422, "missing_skill", "未找到 SKILL.md，请选择标准 Skill ZIP。")
        return result
    except (ValueError, BadZipFile, RuntimeError, zlib.error, EOFError, OverflowError):
        raise Rejected(
            422, "invalid_skill_archive",
            "ZIP 损坏、路径不安全或超限。最大 4 MiB，累计解压 32 MiB，最多 32 个 Skill、3 层内嵌 ZIP。",
        ) from None

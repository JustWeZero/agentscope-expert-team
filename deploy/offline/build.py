"""Build independent, checksummed media from already prepared Docker images."""

import argparse
import hashlib
import json
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NAMES = ("postgres", "rustfs", "runner", "app", "web")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save_image(directory, name, arch, tag):
    ref = f"aet/{name}:{tag}"
    path = directory / f"{name}.tar"
    subprocess.run(
        ["docker", "image", "save", "--platform", f"linux/{arch}", "-o", path, ref],
        check=True,
    )
    image_id = subprocess.check_output(
        [
            "docker",
            "image",
            "inspect",
            "--platform",
            f"linux/{arch}",
            "--format",
            "{{.Id}}",
            ref,
        ],
        text=True,
    ).strip()
    with tarfile.open(path) as archive:
        index = json.load(archive.extractfile("index.json"))
        if image_id not in {item["digest"] for item in index["manifests"]}:
            raise ValueError(f"exported platform manifest differs for {ref}")
        manifest = archive.extractfile("blobs/" + image_id.replace(":", "/")).read()
        if "sha256:" + hashlib.sha256(manifest).hexdigest() != image_id:
            raise ValueError(f"invalid manifest digest for {ref}")
        config_id = json.loads(manifest)["config"]["digest"]
        (record,) = json.load(archive.extractfile("manifest.json"))
        raw = archive.extractfile(record["Config"]).read()
        if "sha256:" + hashlib.sha256(raw).hexdigest() != config_id:
            raise ValueError(f"invalid config digest for {ref}")
        config = json.loads(raw)
        if record["RepoTags"] != [ref] or (config["os"], config["architecture"]) != (
            "linux",
            arch,
        ):
            raise ValueError(f"wrong image or platform in {path}")
    return f"{name}\t{ref}\t{image_id}\t{path.stat().st_size}\t{config_id}\n"


def dependencies(linux, compose, arch, tag):
    root = compose.resolve().parents[1]
    offline = compose / "offline" / arch
    dest = linux / "dependencies"
    dest.mkdir()
    for file in (
        offline / "requirements.txt",
        root / "requirements-runner.lock",
        root / "web/package-lock.json",
    ):
        shutil.copyfile(file, dest / file.name)
    cli = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull",
            "never",
            "--network",
            "none",
            "--rm",
            "--platform",
            f"linux/{arch}",
            "--entrypoint",
            "sh",
            f"aet/app:{tag}",
            "-c",
            "docker --version && sha256sum /usr/local/bin/docker",
        ],
        text=True,
    )
    if cli.splitlines()[-1].split()[0] != digest(offline / "docker"):
        raise ValueError(f"unexpected Docker CLI inside aet/app:{tag}")
    (dest / "docker-cli.txt").write_text(cli, encoding="ascii", newline="\n")


def seal(path):
    sums = "".join(
        f"{digest(file)}  {file.relative_to(path).as_posix()}\n"
        for file in sorted(path.rglob("*"))
        if file.is_file()
    )
    (path / "SHA256SUMS").write_text(sums, encoding="ascii", newline="\n")


def package(args):
    arch = args.arch
    tag = "p6.0" if arch == "amd64" else "p6.0-arm64"
    targets = [args.out / f"kylin-{arch}"]
    if arch == "amd64":
        targets.append(args.out / "windows-amd64")
    for target in targets:
        if target.exists():
            raise FileExistsError(f"{target} exists, choose a fresh --out directory")
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out) as tmp:
        linux = Path(tmp) / targets[0].name
        linux.mkdir()
        project = args.compose.resolve().parents[1]
        files = [
            args.compose / "compose.yaml",
            args.compose / "configure.sh",
            args.ops / "backup.sh",
            args.ops / "release.sh",
            ROOT / "deploy/offline/install.sh",
            ROOT / "docs/runbooks/install.md",
            project / "tests/system/offline/field.sh",
            *(
                project / "docs/runbooks" / f"{name}.md"
                for name in ("onboarding", "restore", "upgrade", "operations")
            ),
        ]
        for source in files:
            (linux / source.name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
            )
        dependencies(linux, args.compose, arch, tag)
        (linux / "api").mkdir()
        for name in ("openapi.json", "index.html"):
            shutil.copyfile(args.api / name, linux / "api" / name)
        (linux / "examples").mkdir()
        for name in ("workflow.py", "workflow.mjs", "workflow.sh", "nginx.conf"):
            (linux / "examples" / name).write_text(
                (args.examples / name).read_text(encoding="utf-8"),
                encoding="utf-8",
                newline="\n",
            )
        (linux / "platform").write_text(arch + "\n", encoding="ascii", newline="\n")
        images = "".join(save_image(linux, name, arch, tag) for name in NAMES)
        (linux / "images.tsv").write_text(images, encoding="ascii", newline="\n")
        if arch == "amd64":
            windows = Path(tmp) / targets[1].name
            shutil.copytree(linux, windows)
            for name in ("start.ps1", "demo.ps1", "qwen.sh"):
                (windows / name).write_text(
                    (ROOT / "deploy/windows" / name).read_text(encoding="utf-8"),
                    encoding="utf-8",
                    newline="\n",
                )
            seal(windows)
        seal(linux)
        for target in targets:
            for attempt in range(6):
                try:
                    (Path(tmp) / target.name).rename(target)
                    break
                except PermissionError:
                    if attempt == 5 or target.exists():
                        raise
                    time.sleep(0.5)
            size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
            print(target, size, "bytes", "SHA256SUMS", digest(target / "SHA256SUMS"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arch", choices=("amd64", "arm64"))
    parser.add_argument("--out", type=Path, default=ROOT / ".runtime/p6/dist")
    parser.add_argument("--compose", type=Path, default=ROOT / "deploy/compose")
    parser.add_argument("--ops", type=Path, default=ROOT / "ops/production")
    parser.add_argument(
        "--api", type=Path, required=True, help="directory with exported offline API"
    )
    parser.add_argument("--examples", type=Path, default=ROOT / "examples")
    package(parser.parse_args())

"""Prepare the Linux wheel cache on a connected build machine, never on site."""

import argparse
import re
import shutil
import subprocess
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}


def matches(path, wheel):
    if not path.is_file() or path.stat().st_size != wheel["size"]:
        return False
    with path.open("rb") as src:
        return "sha256:" + file_digest(src, "sha256").hexdigest() == wheel["hash"]


def choose(package, machine):
    for whl in package.get("wheels", []):
        py, abi, platform = whl["url"][:-4].rsplit("-", 3)[-3:]
        if platform == "any" and "py3" in py.split("."):
            return whl
        if not platform.startswith("manylinux") or not platform.endswith("_" + machine):
            continue
        if py == "cp312" or (
            abi == "abi3" and re.fullmatch("cp3[0-9]+", py) and int(py[2:]) <= 312
        ):
            return whl
    raise ValueError(f"No Linux CPython 3.12 wheel for {package['name']} {machine}")


def fetch(wheel, folder):
    url = wheel["url"]
    target = folder / Path(urlsplit(url).path).name
    if matches(target, wheel):
        return target
    partial = target.with_suffix(".part")
    for cache in (ROOT / "deploy/runner/offline/amd64", folder.parent / "amd64"):
        source = cache / target.name
        if matches(source, wheel):
            shutil.copyfile(source, partial)
            break
    else:
        for host in (url, "https://files.pythonhosted.org" + urlsplit(url).path):
            result = subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--retry",
                    "2",
                    "--max-time",
                    "90",
                    "--proto",
                    "=https",
                    "-o",
                    partial,
                    host,
                ],
                check=False,
            )
            if not result.returncode and matches(partial, wheel):
                break
        else:
            raise RuntimeError(f"Missing or invalid wheel {target.name}")
    partial.replace(target)
    return target


def names(lock):
    return {
        line.partition("==")[0]
        for line in lock.read_text(encoding="utf8").splitlines()
        if re.match(r"^[a-z0-9_.-]+==", line) and "sys_platform ==" not in line
    }


def install_cli(arch, dest):
    expected = {
        "amd64": "23585389cd1f92d7b2a61e0127a93c11011261aadf7fdf83e28a7817bd89e0aa",
        "arm64": "50c7e64dec8530341f9137613e4b8127c5269f3d45219dcf1a197cd8ef5b8512",
    }
    url = (
        "https://download.docker.com/linux/debian/dists/bookworm/pool/stable/"
        f"{arch}/docker-ce-cli_29.9.3-1~debian.12~bookworm_{arch}.deb"
    )
    with tempfile.TemporaryDirectory(dir=dest) as directory:
        package = Path(directory) / "cli.deb"
        subprocess.run(
            ["curl", "-fsSL", "--proto", "=https", "--retry", "2", "-o", package, url],
            check=True,
        )
        with package.open("rb") as src:
            if file_digest(src, "sha256").hexdigest() != expected[arch]:
                raise ValueError("Docker CLI checksum mismatch")
        subprocess.run(["dpkg-deb", "-x", package, directory], check=True)
        (Path(directory) / "usr/bin/docker").replace(dest / "docker")


def prepare(arch):
    dest = ROOT / "deploy/compose/offline" / arch
    runner = ROOT / "deploy/runner/offline" / arch
    for folder in (dest, runner):
        folder.mkdir(parents=True, exist_ok=True)
    export = dest / "requirements.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--offline",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--output-file",
            export.relative_to(ROOT),
        ],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        check=True,
    )
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf8"))
    packages = {p["name"]: p for p in lock["package"]}
    sandbox = names(ROOT / "requirements-runner.lock")
    wheels = {
        name: choose(packages[name], ARCHES[arch]) for name in names(export) | sandbox
    }
    with ThreadPoolExecutor(6) as pool:
        for name, path in zip(
            wheels, pool.map(lambda w: fetch(w, dest), wheels.values())
        ):
            if name in sandbox and not matches(runner / path.name, wheels[name]):
                shutil.copyfile(path, runner / path.name)
    print(
        f"{arch} verified {len(wheels)} wheels, including {len(sandbox)} for the runner"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arch", choices=ARCHES)
    parser.add_argument(
        "--cli", action="store_true", help="also extract Docker CLI using dpkg-deb"
    )
    args = parser.parse_args()
    prepare(args.arch)
    if args.cli:
        install_cli(args.arch, ROOT / "deploy/compose/offline" / args.arch)

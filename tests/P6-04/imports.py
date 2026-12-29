"""Measure Docker image load from production archives under private test names."""

import io
import json
import os
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, encoding="utf8"
    ).strip()


def isolate(source, target, original, alias):
    # Keep every layer, config and platform manifest unchanged. Only rename the tag.
    with tarfile.open(source) as reader, tarfile.open(target, "w") as writer:
        for member in reader:
            content = reader.extractfile(member) if member.isfile() else None
            if member.name in ("index.json", "manifest.json"):
                data = content.read().replace(original.encode(), alias.encode())
                member.size = len(data)
                content = io.BytesIO(data)
            writer.addfile(member, content)


def interrupt(media, tmp, namespace, parts):
    # Run the unmodified native installer. Redirect image operations to private tags.
    shim = tmp / "docker"
    env = dict(
        os.environ,
        REAL=shutil.which("docker"),
        PRIVATE=namespace,
        COPY=str(tmp),
        PATH=f"{tmp}:{os.environ['PATH']}",
    )
    shim.write_text("""#!/bin/bash
set -eu
args=("$@")
case "$1 $2" in
    "image inspect")
        name=${args[-1]#aet/}
        args[-1]="$PRIVATE/${name%:*}:test" ;;
    "image load")
        if [[ ${INTERRUPT:-} == "$4" ]]; then exit 17; fi
        args[-1]="$COPY/$4" ;;
    "version --format"|"compose version") ;;
    *) exit 18 ;;
esac
exec "$REAL" "${args[@]}"
""")
    shim.chmod(0o700)
    for stop, status, loaded, present in [
        ("runner.tar", 17, 2, 0),
        ("", 0, 3, 2),
        ("", 0, 0, 5),
    ]:
        proc = subprocess.run(
            ["sh", "install.sh", "import"],
            check=False,
            cwd=media,
            env=dict(env, INTERRUPT=stop),
            stdout=subprocess.PIPE,
            text=True,
        )
        assert proc.returncode == status, proc
        assert (
            proc.stdout.count("Imported ") == loaded
            and proc.stdout.count("Present ") == present
        )
        print(
            json.dumps(
                {
                    "interrupt": stop,
                    "status": status,
                    "loaded": loaded,
                    "present": present,
                }
            )
        )
    for _, alias, _ in parts:
        docker("image", "rm", "--no-prune", alias)


def measure(media, tmp):
    arch = (media / "platform").read_text().strip()
    namespace = "aet604-" + uuid.uuid4().hex
    parts = []
    for line in (media / "images.tsv").read_text().splitlines():
        name, ref, expected, _size, _config = line.split()
        alias = f"{namespace}/{name}:test"
        target = tmp / f"{name}.tar"
        isolate(media / target.name, target, ref, alias)
        parts.append((target, alias, expected))
    assert len(parts) == 5
    if "--resume" in sys.argv:
        return interrupt(media, tmp, namespace, parts)
    samples = []
    for run in range(5):
        start = time.time_ns()
        milliseconds = []
        for path, alias, expected in parts:
            before = time.perf_counter()
            result = docker("image", "load", "-i", path)
            milliseconds.append(round(1000 * (time.perf_counter() - before), 1))
            assert alias in result, result
            assert (
                docker(
                    "image",
                    "inspect",
                    "--platform",
                    f"linux/{arch}",
                    "--format",
                    "{{.Id}}",
                    alias,
                )
                == expected
            )
        end = time.time_ns()
        pulls = docker(
            "events",
            "--since",
            f"{start / 1e9:.6f}",
            "--until",
            f"{end / 1e9:.6f}",
            "--filter",
            "type=image",
            "--filter",
            "event=pull",
            "--format",
            "{{.Actor.ID}}",
        )
        for _, alias, _ in parts:
            docker("image", "rm", "--no-prune", alias)
        samples.append(round(sum(milliseconds), 1))
        print(
            json.dumps(
                {
                    "arch": arch,
                    "run": run + 1,
                    "started_ns": start,
                    "ended_ns": end,
                    "ms": milliseconds,
                    "total_ms": samples[-1],
                    "verified": len(parts),
                    "pulls": len(pulls.splitlines()),
                }
            ),
            flush=True,
        )
        assert not pulls, "image pull during measurement"
    print(
        json.dumps(
            {
                "arch": arch,
                "median_ms": statistics.median(samples),
                "min_ms": min(samples),
                "max_ms": max(samples),
                "media_bytes": sum(
                    f.stat().st_size for f in media.rglob("*") if f.is_file()
                ),
            }
        )
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        measure(Path(sys.argv[1]), Path(tmp))

"""One attached Docker CLI per disposable Linux container."""

import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from threading import Lock, Timer
from typing import NamedTuple
from uuid import UUID

IMAGE = "python@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b"
MANIFESTS = {
    "amd64": "sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217",
    "arm64": "sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35",
}
GUEST = Path(__file__).resolve().parents[2] / "deploy/runner/guest.py"
LIMITS = (
    "--pull=never",
    "--read-only",
    "--user=65532:65532",
    "--network=none",
    "--ipc=none",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--pids-limit=32",
    "--cpus=0.5",
    "--memory=96m",
    "--memory-swap=96m",
    "--restart=no",
    "--log-driver=none",
    "--tmpfs=/work:rw,noexec,nosuid,nodev,size=4m,mode=0700,uid=65532,gid=65532",
    "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=2m,mode=0700,uid=65532,gid=65532",
    "--workdir=/work",
)
PROXIES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "FTP_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "ftp_proxy",
    "all_proxy",
    "no_proxy",
)
START_TIMEOUT = 30
TIMEOUT = 5
LINE_LIMIT = 352 * 1024
AGENT_REPLY_LIMIT = 640 * 1024  # AgentState, tool interactions and current reply
CID = re.compile("[0-9a-f]{64}")


class _Owner(NamedTuple):
    pool: UUID
    slot: UUID
    allocation: UUID
    holder: UUID
    epoch: int

    @property
    def name(self) -> str:
        return f"aet-{self.pool}-{self.slot}"

    @property
    def labels(self) -> dict[str, str]:
        return {f"aet.{k}": str(v) for k, v in self._asdict().items()}


def _exchange(
    proc: subprocess.Popen, deadline: float, body: dict | None = None
) -> dict:
    # Both the write and the read can block if the attached guest stops responding.
    timer = Timer(deadline - time.monotonic(), proc.kill)
    timer.daemon = True
    timer.start()
    try:
        if body is not None:
            agent_call = body.get("op") in ("infer", "complete", "feedback")
            data = (
                json.dumps(
                    body,
                    separators=(",", ":"),
                    allow_nan=False,
                    ensure_ascii=not agent_call,
                ).encode()
                + b"\n"
            )
            if len(data) > LINE_LIMIT:
                raise RuntimeError("sandbox request too large")
            proc.stdin.write(data)
            proc.stdin.flush()
        limit = (
            AGENT_REPLY_LIMIT
            if body and body.get("op") in ("complete", "feedback")
            else LINE_LIMIT
        )
        line = proc.stdout.readline(limit + 1)
        if len(line) > limit or not line.endswith(b"\n"):
            raise RuntimeError("sandbox channel closed or oversized reply")
        reply = json.loads(line)
        if time.monotonic() >= deadline or not isinstance(reply, dict):
            raise RuntimeError("invalid or late sandbox reply")
        return reply
    except (OSError, ValueError, RecursionError):
        raise RuntimeError("sandbox channel failure") from None
    finally:
        timer.cancel()


class Runtime:
    def __init__(
        self,
        pool: UUID,
        slot: UUID,
        *,
        context: str,
        arch: str,
        emulate: bool = False,
        agent_image: str | None = None,
    ):
        if arch not in MANIFESTS or not context:
            raise ValueError("invalid sandbox platform or context")
        if agent_image is not None and not re.fullmatch(
            "sha256:[0-9a-f]{64}", agent_image
        ):
            raise ValueError("expected a pinned agent image")
        self.pool, self.slot = pool, slot
        self.arch, self.emulate = arch, emulate
        self.agent_image = agent_image
        self._cli = ["docker", "--context", context]

    def _docker(self, *args: str) -> bytes:
        try:
            return subprocess.run(
                [*self._cli, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=TIMEOUT,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError(f"docker {args[0]} failed") from None

    def _image(self) -> str:
        raw = self._docker(
            "image",
            "inspect",
            "--platform",
            "linux/" + self.arch,
            self.agent_image or IMAGE,
        )
        try:
            (image,) = json.loads(raw)
            digest = image["Descriptor"]["digest"]
            config = image["Config"]
            if self.agent_image and (
                config["Labels"].get("aet.agentscope") != "2.0.13"
                or config.get("Entrypoint")
                or config.get("Healthcheck")
            ):
                raise RuntimeError("invalid agent image")
            if (
                digest == (self.agent_image or MANIFESTS[self.arch])
                and image["Os"] == "linux"
                and image["Architecture"] == self.arch
                and not config.get("Volumes")
            ):
                return digest
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
        raise RuntimeError("sandbox image mismatch")

    def preflight(self) -> dict:
        raw = self._docker("info", "--format", "{{json .}}")
        try:
            info = json.loads(raw)
            machine = info["Architecture"]
            native = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
            if (
                info["OSType"] != "linux"
                or info["CgroupVersion"] != "2"
                or native not in MANIFESTS
                or (native != self.arch and not self.emulate)
            ):
                raise RuntimeError("incompatible sandbox engine")
            return {
                "server": info["ServerVersion"],
                "machine": machine,
                "arch": self.arch,
                "cgroup": info["CgroupVersion"],
                "image": self.agent_image or IMAGE,
                "manifest": self._image(),
            }
        except (KeyError, ValueError, TypeError):
            raise RuntimeError("invalid docker info") from None

    def available(self) -> bool:
        try:
            self._image()
            return True
        except RuntimeError:
            return False

    def launch(
        self, holder: UUID, epoch: int, allocation: UUID, marker: str
    ) -> "Container":
        if (
            epoch < 1
            or len(marker) > 256
            or (not re.fullmatch("[0-9]+", marker) and str(UUID(marker)) != marker)
        ):
            raise ValueError("invalid sandbox epoch or marker")
        owner = _Owner(self.pool, self.slot, allocation, holder, epoch)
        deadline = time.monotonic() + START_TIMEOUT
        proc = None
        cid = None
        try:
            with tempfile.TemporaryDirectory(prefix="aet-") as directory:
                path = Path(directory) / "cid"
                # Explicitly unset client-config proxies as well as inherited variables.
                proc = subprocess.Popen(
                    [
                        *self._cli,
                        "run",
                        "-i",
                        "--cidfile",
                        str(path),
                        "--name",
                        owner.name,
                        "--platform=linux/" + self.arch,
                        *LIMITS,
                        *(f"--label={k}={v}" for k, v in owner.labels.items()),
                        *("--env=" + k for k in PROXIES),
                        "--env=AET_INSTANCE=" + marker,
                        self.agent_image or IMAGE,
                        "python",
                        "-I",
                        "-u",
                        "-c",
                        GUEST.read_text("utf-8"),
                        self.arch,
                        *(["agent"] if self.agent_image else []),
                    ],
                    env={k: v for k, v in os.environ.items() if k not in PROXIES},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                ready = _exchange(proc, deadline)
                value = path.read_text("ascii").strip()
                if not CID.fullmatch(value) or proc.poll() is not None:
                    raise RuntimeError("sandbox failed to start")
                cid = value
                return Container(self, owner, proc, cid, ready)
        except BaseException as error:
            if proc is not None:
                self._close(proc, owner, cid)
            if not isinstance(error, (OSError, ValueError)):
                raise
            raise RuntimeError("sandbox launch failed") from None

    def _ids(self, owner: _Owner | None) -> set[str]:
        label = (
            f"aet.allocation={owner.allocation}" if owner else f"aet.pool={self.pool}"
        )
        raw = self._docker("ps", "-aq", "--no-trunc", "--filter", "label=" + label)
        ids = set(raw.decode("ascii", errors="replace").splitlines())
        if any(not CID.fullmatch(cid) for cid in ids):
            raise RuntimeError("invalid sandbox inventory")
        return ids

    def _cleanup(
        self, owner: _Owner | None = None, cid: str | None = None
    ) -> list[str]:
        candidates = {cid} if cid else self._ids(owner)
        if owner and len(candidates) > 1:
            raise RuntimeError("ambiguous sandbox allocation")
        removed = []
        for candidate in candidates:
            try:
                raw = self._docker("container", "inspect", candidate)
            except RuntimeError:
                if candidate in self._ids(owner):
                    raise
                continue
            try:
                (item,) = json.loads(raw)
                labels = item["Config"]["Labels"]
                actual = _Owner(
                    self.pool,
                    UUID(labels["aet.slot"]),
                    UUID(labels["aet.allocation"]),
                    UUID(labels["aet.holder"]),
                    int(labels["aet.epoch"]),
                )
                if (
                    item["Id"] != candidate
                    or item["Name"] != "/" + actual.name
                    or actual.epoch < 1
                    or not actual.labels.items() <= labels.items()
                    or (owner and actual != owner)
                ):
                    raise RuntimeError("sandbox ownership mismatch")
                state = item["State"]["Status"]
                if not owner and state not in {"exited", "dead"}:
                    if state != "created":
                        continue
                    created = datetime.fromisoformat(item["Created"]).timestamp()
                    if time.time() - created <= START_TIMEOUT:
                        continue
            except (KeyError, ValueError, TypeError, AttributeError):
                raise RuntimeError("invalid sandbox ownership or state") from None
            # A reaper cannot force removal: a created container may have just started.
            with suppress(RuntimeError):
                self._docker("rm", *(["-f"] if owner else []), candidate)
            removed.append(candidate)
        if not removed:
            return []
        # A concurrent rm can be in progress after our own rm has already returned.
        for delay in (0, 0.1, 0.3, 0.6):
            if delay:
                time.sleep(delay)
            remaining = self._ids(owner)
            if not owner:
                remaining.intersection_update(removed)
            if not remaining:
                return removed
        raise RuntimeError("sandbox removal unconfirmed")

    def _close(self, proc: subprocess.Popen, owner: _Owner, cid: str | None) -> None:
        try:
            proc.kill()
            proc.wait(timeout=TIMEOUT)
            for stream in (proc.stdin, proc.stdout):
                with suppress(OSError):
                    stream.close()
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("docker channel did not close") from None
        finally:
            self._cleanup(owner, cid)

    def reap(self) -> list[str]:
        return self._cleanup()


class Container:
    def __init__(
        self,
        runtime: Runtime,
        owner: _Owner,
        proc: subprocess.Popen,
        cid: str,
        ready: dict,
    ):
        self._runtime, self._owner, self._proc = runtime, owner, proc
        self.cid, self.ready = cid, ready
        self._io = Lock()
        self._closing = Lock()
        self._closed = False

    def alive(self) -> bool:
        return self._proc.poll() is None

    def exchange(self, body: dict) -> dict:
        deadline = time.monotonic() + TIMEOUT
        if not self._io.acquire(timeout=TIMEOUT):
            raise RuntimeError("sandbox channel busy")
        try:
            return _exchange(self._proc, deadline, body)
        finally:
            self._io.release()

    def close(self) -> None:
        with self._closing:
            if not self._closed:
                self._runtime._close(self._proc, self._owner, self.cid)
                self._closed = True

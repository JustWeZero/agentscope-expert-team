"""Private child pipe. Only the slot receives the scheduler registration secret."""

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from contracts.worker import Ticket


class Pool:
    def __init__(self, url, key, *, pool, slot, context, arch, image):
        self.key = key
        self.args = [
            sys.executable,
            "-E",
            "-s",
            "-u",
            "-X",
            "utf8",
            "-m",
            "app.sandbox",
            "serve",
            "--pool",
            str(pool),
            "--slot",
            str(slot),
            "--context",
            context,
            "--arch",
            arch,
            "--agent-image",
            image,
            "--url",
            url,
        ]

    def __enter__(self):
        env = {
            name: os.environ[name]
            for name in (
                "SystemRoot",
                "PATH",
                "USERPROFILE",
                "HOME",
                "TEMP",
                "TMP",
                "APPDATA",
                "LOCALAPPDATA",
                "DOCKER_CONFIG",
            )
            if name in os.environ
        }
        self.proc = subprocess.Popen(
            self.args,
            cwd=Path(__file__).resolve().parents[2],
            env={**env, "SANDBOX_KEY": self.key},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            self.hello = self._read()
            if "error" in self.hello:
                raise RuntimeError("sandbox registration unavailable")
            self.holder = UUID(self.hello["holder"])
            return self
        except BaseException:
            self.close()
            raise

    def _read(self):
        line = self.proc.stdout.readline(2 * 1024 * 1024)
        if not line.endswith(b"\n"):
            raise RuntimeError("sandbox unavailable")
        return json.loads(line)

    def call(self, op, **body):
        packet = json.dumps(
            {"op": op, **body}, ensure_ascii=False, separators=(",", ":")
        ).encode()
        if len(packet) > 350 * 1024:
            raise ValueError("sandbox frame too large")
        self.proc.stdin.write(packet + b"\n")
        self.proc.stdin.flush()
        reply = self._read()
        if "error" in reply:
            raise PermissionError("sandbox rejected operation")
        return reply["result"]

    def claim(self):
        data = self.call("claim")
        if data:
            ticket = Ticket.model_validate_json(json.dumps(data))
            if ticket.holder != self.holder:
                raise PermissionError("holder mismatch")
            return ticket
        return None

    def close(self):
        try:
            self.proc.communicate(timeout=40)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
            raise

    def __exit__(self, *exc):
        self.close()

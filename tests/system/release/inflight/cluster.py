"""Compose release lab, with dedicated port, project, volumes and issuer."""

import json
import os
import re
import secrets
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
SOURCE = Path(os.getenv("P6_SOURCE", ROOT))
NAME = os.getenv("P606_RUN", "candidate")
assert re.fullmatch("[a-z0-9_-]+", NAME)
OUT = ROOT / ".runtime/p6/inflight" / NAME
SITE = OUT / "site"
PEER = SITE / "fixtures"
PORT = int(os.getenv("P606_PORT", "18066"))
BASE = f"http://127.0.0.1:{PORT}/aet/"
TLS = "https://provider:9443/mcp"
SHELL = ["wsl.exe", "--", "sh"] if os.name == "nt" else ["sh"]


def record(stage, **details):
    event = dict(utc=datetime.now(UTC).isoformat(), stage=stage, **details)
    with (OUT / "evidence.jsonl").open("a", encoding="utf8") as stream:
        print(json.dumps(event, ensure_ascii=False), file=stream)
    print(stage, details, flush=True)


def run(*cmd, stdin=None):
    clean = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("AET_", "COMPOSE_", "TASK_ADMISSION_"))
    }
    result = subprocess.run(
        cmd,
        check=False,
        cwd=SITE,
        env=clean,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf8",
        errors="replace",
    )
    if result.returncode:
        raise RuntimeError(cmd[:3], result.returncode, result.stderr[-500:])
    return result.stdout.strip()


def project():
    value = (SITE / "project").read_text()
    assert re.fullmatch("p606-[a-f0-9]{10}", value)
    return value


def compose(*args):
    return run("docker", "compose", "-p", project(), "--profile", "secondary", *args)


def sql(query):
    return compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "aet",
        "-d",
        "aet",
        "-v",
        "ON_ERROR_STOP=1",
        "-XqAt",
        "-c",
        query,
    )


def ledger(query):
    return run(
        "docker",
        "exec",
        project() + "-provider",
        "python",
        "-c",
        f"import sqlite3;print(sqlite3.connect('/tmp/warehouse.db').execute({query!r}).fetchone()[0])",
    )


def release(*args):
    started = time.perf_counter()
    result = run(*SHELL, "release.sh", *args)
    record(
        "release",
        args=args,
        elapsed_ms=round((time.perf_counter() - started) * 1000),
        result=result[-600:],
    )
    return result


def refresh_views():
    """Apply the operator's view update to the existing 0090 database only."""
    before = json.loads(release("status"))
    service = (SOURCE / "deploy/compose/service.sql").read_bytes()
    run(
        "docker",
        "compose",
        "-p",
        project(),
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "aet",
        "-d",
        "aet",
        "-v",
        "ON_ERROR_STOP=1",
        "--single-transaction",
        "-f",
        "-",
        stdin=service.decode("utf8"),
    )
    after = json.loads(release("status"))
    record(
        "view_retest",
        sha256=sha256(service).hexdigest(),
        old_waiting=before["waiting"],
        new_waiting=after["waiting"],
        remaining_audit=int(
            sql("select count(*) from execution_wait where resumed_epoch is null")
        ),
        exceptions=after["exceptions"],
    )
    assert before["waiting"] == after["waiting"] == 1


def wait_for(predicate, timeout=55):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.35)
    raise TimeoutError(predicate.__name__)


def certificates():
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    (PEER / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    root = ec.generate_private_key(ec.SECP256R1())
    issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "lab-ca")])
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "provider")])
    builder = (
        x509.CertificateBuilder()
        .issuer_name(issuer)
        .not_valid_before(now - timedelta(days=2))
    )
    ca = (
        builder.subject_name(issuer)
        .public_key(root.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_after(now + timedelta(days=10))
        .add_extension(x509.BasicConstraints(True, None), True)
        .sign(root, hashes.SHA256())
    )
    (SITE / "secrets/ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    for label, days in (("expired", -1), ("valid", 5)):
        cert = (
            builder.subject_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_after(now + timedelta(days=days))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName("provider")]), False
            )
            .sign(root, hashes.SHA256())
        )
        (PEER / (label + ".pem")).write_bytes(
            cert.public_bytes(serialization.Encoding.PEM)
        )
    return cert.fingerprint(hashes.SHA256()).hex()


def setup():
    SITE.mkdir(parents=True, exist_ok=False)
    PEER.mkdir()
    (SITE / "project").write_text("p606-" + secrets.token_hex(5))
    for path in (
        "deploy/compose/configure.sh",
        "deploy/compose/compose.yaml",
        "ops/production/release.sh",
    ):
        (SITE / Path(path).name).write_text(
            (SOURCE / path).read_text(encoding="utf8"), encoding="utf8", newline="\n"
        )
    for path in (
        ROOT / "tests/P1-20/protocol/peer.py",
        ROOT / "tests/e2e/external/warehouse.py",
        HERE / "providers.py",
    ):
        shutil.copy(path, PEER)
    for token in ("model_token", "mcp_token"):
        (PEER / token).write_text(secrets.token_hex(24))
    run(*SHELL, "configure.sh", "amd64")
    (SITE / "password").write_text("Trial9" + secrets.token_hex(18))
    (SITE / "secrets/callbacks").write_text(
        json.dumps({"1:1": {"secret": secrets.token_hex(32)}})
    )
    hosts = {
        "ca_file": "/run/secrets/ca.pem",
        "networks": ["172.16.0.0/12", "10.0.0.0/8", "192.168.0.0/16"],
    }
    models = [
        dict(id="lab", label="内网模型", base="https://provider:8443/v1", **hosts)
    ]
    mcp = [dict(endpoint=TLS, certificate_sha256=certificates(), **hosts)]
    env = SITE / ".env"
    config = {
        "AET_VERSION": "p6rc",
        "AET_PORT": PORT,
        "AET_SLOW_MS": 800,
        "AET_TRACE": 1,
        "AET_MODEL_TARGETS": "'" + json.dumps(models) + "'",
        "AET_MCP_TARGETS": "'" + json.dumps(mcp) + "'",
        "COMPOSE_PROJECT_NAME": project(),
        "COMPOSE_PROFILES": "secondary",
    }
    lines = [
        line
        for line in env.read_text().splitlines()
        if line.partition("=")[0] not in config
    ]
    env.write_text(
        "\n".join(lines + [f"{k}={v}" for k, v in config.items()]) + "\n", newline="\n"
    )
    compose("up", "-d", "--pull", "never", "--wait", "--wait-timeout", "160")
    run(
        "docker",
        "run",
        "--pull",
        "never",
        "-d",
        "--name",
        project() + "-provider",
        "--network",
        project() + "_default",
        "--network-alias",
        "provider",
        "-v",
        f"{PEER}:/fixtures:ro",
        "aet/app:p6rc",
        "python",
        "/fixtures/providers.py",
    )
    revision = sql("select max(version) from schema_migrations")
    assert revision == "90"
    images = {
        tag: run("docker", "image", "inspect", "aet/app:" + tag, "--format", "{{.Id}}")
        for tag in ("p6rc", "p6.0")
    }
    record("setup", project=project(), revision=revision, images=images)
    release("status")


if __name__ == "__main__":
    setup()

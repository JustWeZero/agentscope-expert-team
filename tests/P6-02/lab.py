"""Private endpoint and accounts for P6-02. Reuse only the project created by startup.py."""

import json
import secrets
import shutil
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from startup import HERE, ROOT, SITE, TAG, compose, run


def fixture():
    folder = SITE / "peer"
    folder.mkdir()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "model")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("model")]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    (folder / "ca.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (folder / "credential").write_text(secrets.token_hex(24))
    shutil.copy(ROOT / "tests/P1-20/protocol/peer.py", folder)
    shutil.copy(HERE / "model.py", folder)
    shutil.copy(folder / "ca.pem", SITE / "secrets")
    project = (SITE / "project").read_text()
    run(
        "docker",
        "run",
        "-d",
        "--name",
        project + "-model",
        "--pull",
        "never",
        "--network",
        project + "_default",
        "--network-alias",
        "model",
        "-v",
        f"{folder}:/peer:ro",
        f"aet/app:{TAG}",
        "python",
        "/peer/model.py",
    )
    config = [
        {
            "id": "internal",
            "label": "受控测试",
            "base": "https://model:8443/v1",
            "networks": ["172.16.0.0/12", "10.0.0.0/8", "192.168.0.0/16"],
            "ca_file": "/run/secrets/ca.pem",
        }
    ]
    env = SITE / ".env"
    env.write_text(
        env.read_text()
        .replace(
            "AET_MODEL_TARGETS='[]'", "AET_MODEL_TARGETS='" + json.dumps(config) + "'"
        )
        .replace("AET_SLOW_MS=15000", "AET_SLOW_MS=300")
    )
    (SITE / "accounts").write_text(
        json.dumps(
            {
                role: {
                    "email": role + "@example.test",
                    "password": "Site" + secrets.token_hex(14) + "7",
                }
                for role in ("admin", "owner", "member")
            }
        )
    )
    compose("up", "-d", "--wait", "--wait-timeout", "160", "--pull", "never")


if __name__ == "__main__":
    fixture()

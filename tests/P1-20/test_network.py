import asyncio
import ipaddress
import socket
import ssl
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import SecretStr

from app.models import network
from app.models.broker import Connection
from app.models.protocol import verify
from app.storage import Scope
from contracts.models import Blocked

sys.path.insert(0, str(Path(__file__).parent / "protocol"))
from peer import Handler, peer


def internal(**options):
    return network.Target(
        **(
            dict(
                id="private",
                label="测试",
                base="https://model.test/v1",
                networks=["10.9.0.0/16"],
            )
            | options
        )
    )


@pytest.mark.parametrize(
    "change",
    [
        {"base": "https://user@model.test/v1"},
        {"base": "http://model.test/v1"},
        {"base": "https://model.test/v1/../outside"},
        {"base": "https://model.test/v1?forward=1"},
        {"networks": ["0.0.0.0/0"]},
        {"networks": ["127.0.0.1/32"]},
        {"networks": ["169.254.0.0/16"]},
        {"id": "local-vllm", "base": "http://127.0.0.1:80/v1", "networks": []},
    ],
)
def test_exclude_external_or_arbitrary_routes(change):
    with pytest.raises(ValueError):
        internal(**change)


def dns(monkeypatch, *answers):
    original = socket.getaddrinfo

    def resolve(name, port, *args, **kwargs):
        if name in ("model.test", b"model.test"):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in answers
            ]
        ipaddress.ip_address(name.decode() if isinstance(name, bytes) else name)
        return original(name, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


def test_pin_dns_and_reject_mixed_answers(monkeypatch):
    target = internal()
    endpoint = target.base + "/models"
    dns(monkeypatch, "10.9.1.4", "192.0.2.10")
    with pytest.raises(Blocked):
        asyncio.run(target.resolve(endpoint, {}))
    dns(monkeypatch, "10.9.1.4")
    headers = {}
    url, extensions = asyncio.run(target.resolve(endpoint, headers))
    assert str(url) == "https://10.9.1.4/v1/models"
    assert headers == {"Host": "model.test"} and extensions == {
        "sni_hostname": "model.test"
    }
    with pytest.raises(Blocked):
        asyncio.run(target.resolve(target.base + "/other", {}))


def tls(tmp_path):
    def issue(subject, signer=None):
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, subject)])
        private = ec.generate_private_key(ec.SECP256R1())
        issuer, key = (signer[0].subject, signer[1]) if signer else (name, private)
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer)
            .public_key(private.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=2))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(
                x509.BasicConstraints(ca=not signer, path_length=None), critical=True
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(subject)]), critical=False
            )
            .sign(key, hashes.SHA256())
        )
        return cert, private

    root = issue("ca.test")
    leaf, key = issue("model.test", root)
    pem = serialization.Encoding.PEM
    ca = tmp_path / "ca.pem"
    ca.write_bytes(root[0].public_bytes(pem))
    chain = tmp_path / "chain.pem"
    chain.write_bytes(
        key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        + leaf.public_bytes(pem)
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(chain)
    return server, str(ca)


def test_private_ca_and_tool_feedback(tmp_path, monkeypatch):
    server, ca = tls(tmp_path)
    dns(monkeypatch, "127.0.0.1")
    monkeypatch.setattr(network, "PRIVATE", (ipaddress.ip_network("127.0.0.1/32"),))
    with peer() as service:
        service.socket = server.wrap_socket(service.socket, server_side=True)
        base = f"https://model.test:{service.server_port}/v1"
        key = SecretStr(service.secret)
        insecure = internal(base=base, networks=["127.0.0.1/32"])

        def check():
            return None

        with pytest.raises(httpx.ConnectError):
            asyncio.run(insecure.discover(key, check))
        target = internal(base=base, networks=["127.0.0.1/32"], ca_file=ca)
        assert asyncio.run(target.discover(key, check)) == [service.model]
        route = Connection(
            Scope(1, 1, 1, 1),
            uuid4(),
            target.id,
            service.model,
            "live",
            base + "/chat/completions",
            uuid4(),
        )
        report = asyncio.run(verify(target.gateway(route, key), route, recheck=check))
        assert report["number"] == report["answer"] and len(service.book) == 2


def test_no_redirects(monkeypatch):
    with peer() as sink, peer() as source:

        def redirect(self):
            if self.server is sink:
                sink.book.append("forwarded")
            self.send_response(307)
            self.send_header("Location", sink.base + "/models")
            self.end_headers()

        monkeypatch.setattr(Handler, "do_GET", redirect)
        target = network.Target(id="local-vllm", label="test", base=source.base)
        with pytest.raises(Blocked):
            asyncio.run(target.discover(SecretStr(source.secret), lambda: None))
        assert sink.book == []

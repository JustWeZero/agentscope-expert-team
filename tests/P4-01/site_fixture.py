import json
import secrets
import ssl
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from ipaddress import ip_address
from threading import Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def certificates(folder):
    def issue(name, parent=None):
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(UTC)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        cert = (
            x509.CertificateBuilder().subject_name(subject).public_key(key.public_key())
            .issuer_name(parent[0].subject if parent else subject)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=not parent, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name), x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
            .sign(parent[1] if parent else key, hashes.SHA256())
        )
        return cert, key

    root = issue("Fixture CA")
    cert, key = issue("localhost", root)
    pem = serialization.Encoding.PEM
    ca = Path(folder, "ca.pem")
    chain = Path(folder, "server.pem")
    ca.write_bytes(root[0].public_bytes(pem))
    chain.write_bytes(cert.public_bytes(pem) + key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    return str(ca), str(chain), cert.fingerprint(hashes.SHA256()).hex()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = request["method"]
        site = self.server
        site.events.append(method)
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        status = 200
        data = None
        if token not in site.tokens:
            status = 401
        elif site.fault == "redirect":
            status = 307
        elif site.fault == "echo":
            data = {"token": token}
        elif method == "initialize":
            data = {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "private-ca", "version": "1"},
            }
        elif method == "notifications/initialized":
            status = 202
        elif method == "tools/list":
            data = {"tools": [{"name": "lookup", "annotations": {"readOnlyHint": True, "destructiveHint": False}, "inputSchema": {"type": "object"}}]}
        elif method == "tools/call" and request["params"]["name"] == "lookup":
            data = {"content": [], "structuredContent": {"quantity": len(site.events)}}
        else:
            status = 400
        body = json.dumps({
            "id": request.get("id"), "jsonrpc": "2.0", "result": data,
        }).encode() if data else b""
        self.send_response(status)
        if status == 307:
            self.send_header("Location", site.url + "-other")
        if site.subject:
            self.send_header("MCP-Subject", site.subject)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def secure_site(folder):
    ca, chain, digest = certificates(folder)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as site:
        site.url = f"https://127.0.0.1:{site.server_port}/mcp"
        site.policy = dict(endpoint=site.url, ca_file=ca, certificate_sha256=digest,
                           networks=["127.0.0.1/32"])
        site.socket = context.wrap_socket(site.socket, server_side=True)
        site.tokens = [secrets.token_hex(24) for _ in range(2)]
        site.fault = None
        site.events = []
        site.subject = "internal-user"
        thread = Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            yield site
        finally:
            site.shutdown()
            thread.join(5)

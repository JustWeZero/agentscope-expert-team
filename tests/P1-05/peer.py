import json
import multiprocessing
import re
import socket
import sqlite3
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.synchronize import Event
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import unquote


@dataclass
class Peer:
    port: int
    pid: int
    posted: Event
    release: Event
    _path: Path

    def audit(self):
        with closing(sqlite3.connect(self._path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            requests = db.execute("SELECT * FROM requests ORDER BY rowid").fetchall()
            postings = db.execute(
                "SELECT op_id, business_id, units, receipt_id FROM postings ORDER BY seq"
            ).fetchall()
            return {
                "requests": list(map(dict, requests)),
                "postings": list(map(dict, postings)),
            }


def _serve(path, profiles, posted, release, control):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE requests (
                method TEXT, path TEXT, op_id TEXT, mode TEXT, status, request_id TEXT,
                received_utc TEXT, precommit_ms REAL, business_id TEXT, echoed_op TEXT
            );
            CREATE TABLE postings (
                seq INTEGER PRIMARY KEY, mode TEXT, op_id TEXT, business_id TEXT, units INTEGER,
                receipt_id TEXT AS ('receipt-' || seq) STORED
            );
        """)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _respond(self):
            received = datetime.now(UTC).isoformat()
            start = perf_counter()
            route = re.fullmatch(r"/(lookup|blind)/ops/([^/]+)", self.path)
            if not route:
                self.send_error(404)
                return
            mode, op_id = route[1], unquote(route[2])
            fault = profiles.get(op_id, "normal")
            post = self.command == "POST"
            if post:
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))

            with closing(sqlite3.connect(path)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE")
                if post:
                    row = db.execute(
                        """INSERT INTO postings(mode, op_id, business_id, units) VALUES (?, ?, ?, ?)
                           RETURNING op_id, business_id, units, receipt_id""",
                        (mode, op_id, data["business_id"], data["units"]),
                    ).fetchone()
                    status = {
                        "drop": "disconnect",
                        "wrong": "disconnect",
                        "accepted": 202,
                    }.get(fault, 201)
                    body = {"op_id": op_id} if status == 202 else dict(row)
                elif mode == "blind":
                    status, body = 405, {}
                else:
                    row = db.execute(
                        """SELECT op_id, business_id, units, receipt_id FROM postings
                           WHERE mode = ? AND op_id = ? ORDER BY seq DESC LIMIT 1""",
                        (mode, op_id),
                    ).fetchone()
                    status, body = (200, dict(row)) if row else (404, {})
                    if row and fault == "wrong":
                        body["op_id"] = f"wrong-{op_id}"
                request_id = self.headers.get("X-Request-Id", "")
                elapsed_ms = (perf_counter() - start) * 1000
                db.execute(
                    "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.command,
                        self.path,
                        op_id,
                        mode,
                        status,
                        request_id,
                        received,
                        round(elapsed_ms, 3),
                        data["business_id"] if post else None,
                        body.get("op_id") if status != "disconnect" else None,
                    ),
                )

            if status == "disconnect":
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if post and fault == "late":
                posted.set()
                release.wait(15)
            payload = json.dumps(body).encode()
            with suppress(ConnectionError):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        do_GET = do_POST = _respond

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = False
        server.timeout = 0.05
        control.send(server.server_port)
        while not control.poll():
            server.handle_request()


@contextmanager
def service(profiles):
    ctx = multiprocessing.get_context("spawn")
    posted, release = ctx.Event(), ctx.Event()
    parent, child = ctx.Pipe()
    with TemporaryDirectory() as directory, parent:
        path = Path(directory) / "peer.sqlite"
        process = ctx.Process(
            target=_serve, args=(path, profiles, posted, release, child)
        )
        process.start()
        child.close()
        try:
            yield Peer(parent.recv(), process.pid, posted, release, path)
        finally:
            release.set()
            if process.is_alive():
                parent.send(None)
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join()
            code = process.exitcode
            process.close()
            if code:
                raise RuntimeError(f"Peer exited with code {code}")

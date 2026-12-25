import contextlib
import secrets
import socket
import subprocess
import tempfile
from pathlib import Path


@contextlib.contextmanager
def cluster():
    here = Path(__file__).resolve().parent / ".runtime"
    bin = here / "package" / "native" / "bin"

    def run(exe, *args):
        subprocess.run(
            [str(bin / (exe + ".exe")), *args],
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
        )

    with tempfile.TemporaryDirectory(dir=here, prefix="cluster_") as root:
        data = Path(root) / "pg"
        pw = secrets.token_hex(24)
        f = Path(root) / "password"
        f.write_text(pw + "\n", encoding="ascii")
        run(
            "initdb",
            "-D",
            data,
            "-U",
            "lease",
            "-E",
            "UTF8",
            "--locale=C",
            "--auth=scram-sha-256",
            "--pwfile",
            f,
        )
        f.unlink()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        opts = f"-h 127.0.0.1 -p {port} -c timezone=UTC -c log_min_messages=warning"
        run("pg_ctl", "-D", data, "-l", here / "server.log", "-o", opts, "-w", "start")
        try:
            yield {
                "host": "127.0.0.1",
                "port": port,
                "user": "lease",
                "dbname": "postgres",
                "password": pw,
                "connect_timeout": 5,
                "options": "-c statement_timeout=8000",
            }
        finally:
            run("pg_ctl", "-D", data, "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    import psycopg

    with cluster() as cfg, psycopg.connect(**cfg) as db:
        print(
            db.execute(
                "select version(),current_setting('fsync'),current_setting('synchronous_commit'),current_setting('transaction_isolation')"
            ).fetchone()
        )

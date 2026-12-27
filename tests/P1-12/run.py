"""P1-12 isolated acceptance runner. See README.md for archived commands."""

import hashlib
import json
import platform
import sys

import boto3
import lab
import psycopg
from lab import HERE, ROOT, cluster, db, emit, install, scheduler
from writes import writes


def main():
    assert __debug__
    mode = sys.argv[1] if len(sys.argv) > 1 else "full"
    assert mode in ("full", "operations", "storage", "performance")
    source = [
        *HERE.glob("*.py"),
        *(ROOT / "app/checkpoints").glob("*.py"),
        *(ROOT / "app/operations").glob("*.py"),
        *(ROOT / "db/migrations").glob("*.sql"),
        ROOT / "db/checkpoint_grants.sql",
        ROOT / "db/operation_grants.sql",
        ROOT / "tests/P1-03/checkpoint.py",
        ROOT / "app/scheduler/queue.py",
        ROOT / "tests/P1-03/cluster.py",
        ROOT / "tests/P1-01/probe.py",
        ROOT / "tests/P1-05/peer.py",
    ]
    emit(
        "environment",
        args=sys.argv[1:],
        windows=platform.platform(),
        python=platform.python_version(),
        docker=lab.docker(
            "info",
            "--format",
            "{{.ServerVersion}} {{.Architecture}} {{.NCPU}} {{.MemTotal}}",
        ),
        psycopg=psycopg.__version__,
        boto3=boto3.__version__,
        postgres=lab.PG,
        rustfs=lab.FS,
        sha256_lf={
            p.relative_to(ROOT).as_posix(): hashlib.sha256(
                p.read_bytes().replace(b"\r\n", b"\n")
            ).hexdigest()
            for p in sorted(source)
        },
    )
    with cluster(mode != "operations") as ids:
        with db() as control:
            install(control)
            with scheduler() as conn:
                if mode in ("operations", "full"):
                    writes(control, conn)
                if mode in ("storage", "full"):
                    from storage import matrix

                    matrix(control, conn, ids)
                if mode == "performance":
                    from performance import samples

                    def usage(phase):
                        stats = lab.docker(
                            "stats", "--no-stream", "--format", "{{json .}}", *ids
                        )
                        emit(
                            "usage",
                            phase=phase,
                            services=[json.loads(line) for line in stats.splitlines()],
                        )

                    usage("before")
                    samples(control, conn)
                    usage("after")
        if mode in ("storage", "full"):
            from storage import restart

            restart(ids)
    emit("PASS", mode=mode, shutdown=True)


if __name__ == "__main__":
    main()

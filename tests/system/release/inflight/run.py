"""Run from the repository root. The local database and provider are dedicated to this test."""

from contextlib import closing
from hashlib import sha256

import anomaly
import cluster
import drain
import resume
import switch
import workload

if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions must be enabled")
    cluster.setup()
    cluster.record(
        "script", sha256=sha256((cluster.SITE / "release.sh").read_bytes()).hexdigest()
    )
    cluster.release("smoke")
    with closing(workload.api()) as user:
        workload.setup(user)
        workload.park(user)
        cluster.refresh_views()
        drain.run_drain(user)
    switch.switch("roll")
    switch.switch("rollback")
    anomaly.exercise()
    with closing(workload.api()) as user:
        resume.finish(user)
        anomaly.terminal(user)

"""Recreate the verified P1-15a working tree, then alternate it with the candidate."""

import io
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from perf import ROOT, digest, main


def restore(path):
    archive = subprocess.check_output(
        ["git", "archive", "--format=zip", "157edd7", "app", "db", "contracts"],
        cwd=ROOT,
    )
    with ZipFile(io.BytesIO(archive)) as files:
        files.extractall(path)
    subprocess.run(
        ["git", "apply", "--unidiff-zero", HERE / "0013.patch"], cwd=path, check=True
    )
    shutil.copyfile(
        ROOT / "db/migrations/0013_requests.sql",
        path / "db/migrations/0013_requests.sql",
    )
    assert (
        digest(path)
        == "a7561a4f1e6ac6b654ed01ea5f14c2707451b564fd559bf458e8f0f83a78ed4b"
    )


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        restore(Path(tmp))
        sys.argv.extend(["--baseline", tmp])
        main()

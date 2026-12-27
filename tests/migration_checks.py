"""Expected migration order for current-release tests."""

import re
from pathlib import Path


def migration_names(directory: Path) -> list[str]:
    names = sorted(path.name for path in directory.glob("*.sql") if path.is_file())
    assert names, f"No migration files in {directory}"
    for version, name in enumerate(names, 1):
        assert re.fullmatch(rf"{version:04d}_[a-z][a-z0-9_]*\.sql", name), (
            f"Expected migration {version:04d} in {directory}, found {name}"
        )
    return names

"""Allow only explicit, bounded version-one data shapes to control presentation."""

import json
from math import isfinite

INLINE_LIMIT = 4096


def number(value):
    return type(value) in (float, int) and abs(value) <= 2**53 - 1 and isfinite(value)


def inspect(text: str, error: str | None = None) -> tuple[str, str]:
    if error:
        return "text", "error"
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return "text", "unknown"
    if not isinstance(value, dict):
        return "text", "unknown"
    if (
        value.get("error") is not None
        or value.get("isError")
        or value.get("status") in ("failed", "error", "conflict", "timeout")
    ):
        return "text", "error"
    kind, columns, rows = value.get("kind"), value.get("columns"), value.get("rows")
    if (
        type(value.get("version")) is not int
        or value["version"] != 1
        or kind not in ("table", "bar")
        or not isinstance(columns, list)
        or not 1 <= len(columns) <= 30
        or not all(isinstance(c, str) and c.strip() and len(c) <= 100 for c in columns)
        or len(set(columns)) != len(columns)
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 500
    ):
        return "text", "unknown"
    for row in rows:
        if not isinstance(row, list) or len(row) != len(columns):
            return "text", "unknown"
        if kind == "bar":
            if not (
                len(row) == 2
                and isinstance(row[0], str)
                and row[0].strip()
                and number(row[1])
            ):
                return "text", "unknown"
        elif not all(x is None or isinstance(x, (bool, str)) or number(x) for x in row):
            return "text", "unknown"
    return kind, "unknown"

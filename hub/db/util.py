"""ULIDs and UTC ISO-8601 timestamps."""

from __future__ import annotations

from datetime import UTC, datetime

from ulid import ULID


def new_id() -> str:
    return str(ULID())


def now() -> str:
    """UTC ISO-8601, second-and-millisecond precision, 'Z' suffix (sorts lexicographically)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

"""SPEED: "Speed and size" on the System page, from the line of numbers the nightly self-test writes (ops/measure.py). One small file
read, nothing measured here. Only numbers are shown, each rebuilt here; one that was not taken is "not known", never 0."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.console import timefmt
from hub.console.dod import _data_dir

DAYS = 14
MAX_BYTES = 1024 * 1024
NOT_KNOWN = "not known"


def _num(row: dict[str, Any], part: str, key: str) -> float | None:
    got = row.get(part)
    v = got.get(key) if isinstance(got, dict) else None
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0 else None


def seconds(s: float | None) -> str:
    if s is None:
        return NOT_KNOWN
    if s < 90:
        return f"{s:.0f} s"
    return f"{s / 60:.0f} min" if s < 5400 else f"{s / 3600:.1f} h"


def millis(ms: float | None) -> str:
    if ms is None:
        return NOT_KNOWN
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def _count(n: float | None, unit: str = "") -> str:
    return NOT_KNOWN if n is None else f"{n:,.0f}{unit}"


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        if path.stat().st_size > MAX_BYTES:
            return []
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
            datetime.strptime(row["day"], "%Y-%m-%d")
        except (ValueError, KeyError, TypeError):  # a line that is no day
            continue
        out.append(row)
    return sorted(out, key=lambda r: r["day"])


def _shown(row: dict[str, Any]) -> dict[str, str]:
    asked = row.get("answers_ms")
    slow = [_num(row, "answers_ms", k) for k in asked] if isinstance(asked, dict) else []
    return {
        "day": timefmt.md12(row["day"]),
        "half": seconds(_num(row, "delivery_s", "half")),
        "most": seconds(_num(row, "delivery_s", "nine_of_ten")),
        "unread": _count(_num(row, "delivery_s", "unread")),
        "answer": millis(max((v for v in slow if v is not None), default=None)),
        "still": millis(_num(row, "stood_still", "longest_ms")),
        "refused": _count(_num(row, "refusals", "n")),
        "database": _count(_num(row, "sizes_mb", "database"), " MB"),
        "memory": _count(_num(row, "memory_mb", "hub+brain"), " MB"),
    }


def speed_view(settings: Any) -> list[dict[str, str]]:
    """The last days, newest first; [] = nothing was measured yet."""
    return [_shown(r) for r in reversed(_rows(_data_dir(settings) / "measures.jsonl")[-DAYS:])]

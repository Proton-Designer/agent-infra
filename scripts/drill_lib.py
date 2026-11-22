#!/usr/bin/env python3
"""Pure logic for the resilience drills (scripts/drill-neo4j.sh, scripts/drill-restart.sh): stdlib only.

drill_lib.py compare BEFORE.json AFTER.json [--tolerance-pct P] [--quiet]
    BEFORE/AFTER are `brain counts` JSON ({notes, links, embedded, suggested}). Exit 0 = restored, 1 = not.
    notes and links must match within P percent (default 0: exact). embedded must come back too (only checked when
    BEFORE had embeddings); suggested links are informational (they are recomputed, never a failure).
drill_lib.py table < rows
    rows are TAB-separated `name<TAB>PASS|FAIL|SKIP<TAB>detail`; prints the table, exit 1 if any FAIL
    (or if there are no rows at all: a drill that checked nothing did not pass).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

KEYS = ("notes", "links", "embedded", "suggested")


def load(path: str) -> dict[str, int]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("counts must be a JSON object")
    out: dict[str, int] = {}
    for k in KEYS:
        v = raw.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"counts[{k!r}] must be a non-negative integer")
        out[k] = v
    return out


def within(before: int, after: int, pct: float) -> bool:
    """after is not below before by more than pct percent (extra rows after the drill, e.g. notes added to
    Drive meanwhile, are fine: the drill proves nothing was LOST)."""
    if after >= before:
        return True
    return (before - after) * 100.0 <= before * pct


def compare(
    before: dict[str, int], after: dict[str, int], pct: float = 0.0
) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for k in ("notes", "links"):
        ok = within(before[k], after[k], pct)
        rows.append((k, "PASS" if ok else "FAIL", f"before={before[k]} after={after[k]}"))
    if before["embedded"] > 0:
        ok = within(before["embedded"], after["embedded"], pct)
        rows.append(
            (
                "embedded",
                "PASS" if ok else "FAIL",
                f"before={before['embedded']} after={after['embedded']}",
            )
        )
    else:
        rows.append(("embedded", "SKIP", "no embeddings before the drill"))
    rows.append(
        (
            "suggested",
            "SKIP",
            f"informational: before={before['suggested']} after={after['suggested']}",
        )
    )
    if before["notes"] == 0:
        rows = [
            ("notes", "FAIL", "the graph was empty BEFORE the drill: nothing to compare")
        ] + rows[1:]
    return rows


def render(rows: list[tuple[str, str, str]]) -> tuple[str, bool]:
    width = max((len(r[0]) for r in rows), default=4)
    lines = [f"{'CHECK'.ljust(width)}  RESULT  DETAIL"]
    lines += [f"{n.ljust(width)}  {s.ljust(6)}  {d}" for n, s, d in rows]
    ok = bool(rows) and not any(s == "FAIL" for _, s, _ in rows)
    lines.append("OVERALL: " + ("PASS" if ok else "FAIL"))
    return "\n".join(lines), ok


def write_evidence(directory: Path, name: str, rc: int, table: Path) -> int:
    import os
    import re
    from datetime import UTC, datetime

    if not re.fullmatch(r"[a-z0-9-]{1,40}", name):
        return 2
    now = datetime.now(UTC)
    try:
        body = table.read_text(encoding="utf-8")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / f"{name}-{now:%Y-%m-%dT%H%M%SZ}.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(
                f"RESULT: {'PASS' if rc == 0 else 'FAIL'}\nAT: {now.isoformat(timespec='seconds')}\n\n{body}"
            )
    except OSError as e:
        print(f"cannot write the evidence file: {e.strerror}", file=sys.stderr)
        return 1
    print(f"evidence: {path}")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "compare":
        pct, quiet, files = 0.0, False, []
        it = iter(rest)
        for a in it:
            if a == "--tolerance-pct":
                try:
                    pct = float(next(it))
                except (StopIteration, ValueError):
                    print("--tolerance-pct needs a number", file=sys.stderr)
                    return 2
                if not 0 <= pct <= 100:
                    print("--tolerance-pct must be 0..100", file=sys.stderr)
                    return 2
            elif a == "--quiet":
                quiet = True
            else:
                files.append(a)
        if len(files) != 2:
            print("usage: compare BEFORE.json AFTER.json", file=sys.stderr)
            return 2
        try:
            rows = compare(load(files[0]), load(files[1]), pct)
        except (OSError, ValueError) as e:  # json.JSONDecodeError is a ValueError
            print(f"cannot read counts: {e}", file=sys.stderr)
            return 1
        text, ok = render(rows)
        if not quiet:
            print(text)
        return 0 if ok else 1
    if cmd == "table":
        rows = []
        for line in sys.stdin:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and parts[1] in ("PASS", "FAIL", "SKIP"):
                rows.append((parts[0], parts[1], parts[2] if len(parts) > 2 else ""))
        text, ok = render(rows)
        print(text)
        return 0 if ok else 1
    if cmd == "evidence":
        if len(rest) != 4 or not rest[2].lstrip("-").isdigit():
            print("usage: evidence DIR NAME RC TABLE.txt", file=sys.stderr)
            return 2
        return write_evidence(Path(rest[0]), rest[1], int(rest[2]), Path(rest[3]))
    print(f"unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

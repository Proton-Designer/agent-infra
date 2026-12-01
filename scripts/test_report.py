"""Summarise a pytest --junitxml file as markdown: totals, counts, the slowest tests, files and areas (FAST-TESTS).

    uv run python scripts/test_report.py run-junit.xml "title" > report.md

A test's time is its own call time as pytest measured it (set-up and tear-down are inside the figure junit gives). With
pytest-xdist the sum of test times is CPU time spread over the workers, so it is larger than the wall clock.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from typing import NamedTuple


class Row(NamedTuple):
    id: str
    file: str
    time: float
    outcome: str


def file_of(classname: str) -> str:
    """tests.console.test_x or tests.console.test_x.TestClass -> tests/console/test_x.py"""
    parts = classname.split(".")
    for i, part in enumerate(parts):
        if part.startswith("test_") or part == "conftest":
            return "/".join(parts[: i + 1]) + ".py"
    return "/".join(parts)


def load(path: str) -> list[Row]:
    rows = []
    for case in ET.parse(path).getroot().iter("testcase"):
        outcome = "passed"
        for tag in ("failure", "error", "skipped"):
            if case.find(tag) is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
        classname = case.get("classname", "")
        rows.append(
            Row(
                f"{classname}::{case.get('name', '')}",
                file_of(classname),
                float(case.get("time", 0)),
                outcome,
            )
        )
    return rows


def area(file: str) -> str:
    parts = file.split("/")
    return "/".join(parts[:-1]) if len(parts) > 1 else file


def table(head: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def main(argv: list[str]) -> int:
    rows = load(argv[1])
    title = argv[2] if len(argv) > 2 else "pytest run"
    count: dict[str, int] = defaultdict(int)
    for r in rows:
        count[r.outcome] += 1
    total = sum(r.time for r in rows)
    by_file: dict[str, float] = defaultdict(float)
    by_area: dict[str, float] = defaultdict(float)
    n_file: dict[str, int] = defaultdict(int)
    for r in rows:
        by_file[r.file] += r.time
        by_area[area(r.file)] += r.time
        n_file[r.file] += 1
    print(f"# {title}\n")
    print(f"- tests: {len(rows)} ({', '.join(f'{k} {v}' for k, v in sorted(count.items()))})")
    print(f"- sum of test times: {total:.0f} s ({total / 60:.1f} min)\n")
    print("## Slowest 60 tests\n")
    slow = sorted(rows, key=lambda r: -r.time)[:60]
    print(table(["s", "test"], [[f"{r.time:.2f}", f"`{r.id}`"] for r in slow]))
    print("\n## Slowest 15 files\n")
    files = sorted(by_file.items(), key=lambda kv: -kv[1])[:15]
    print(table(["s", "tests", "file"], [[f"{v:.1f}", str(n_file[k]), f"`{k}`"] for k, v in files]))
    print("\n## Areas (directory)\n")
    areas = sorted(by_area.items(), key=lambda kv: -kv[1])
    print(
        table(
            ["s", "share", "area"],
            [[f"{v:.0f}", f"{100 * v / total:.0f}%", f"`{k}`"] for k, v in areas[:25]],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

"""The table counts only mechanics with a run behind them, keeps a red one red and shows an unrun one as empty."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.breakit import table


def _row(key: str, mechanic: str, colour: str, **more: str) -> dict[str, str]:
    base = {
        "key": key,
        "mechanic": mechanic,
        "broken": key,
        "detected": "",
        "recovered": "",
        "says": "",
        "note": "",
        "run": "now",
    }
    return {**base, "colour": colour, **more}


def _render(tmp_path: Path, *rows: dict[str, str]) -> str:
    path = tmp_path / "rows.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return table.render(table.read(path))


def test_counts_only_what_was_run_and_says_why_for_what_cannot_be(tmp_path: Path) -> None:
    out = _render(
        tmp_path,
        _row("a", "hub (8700)", "green"),
        _row("b", "hub (8700)", "red"),
        _row("c", "deploy", "empty"),
    )
    assert (
        f"1 of {len(table.MECHANICS)} mechanics have a run behind them; 1 of those have a red fault."
        in out
    )
    assert "| Neo4j | not run yet |" in out and "| Ollama | cannot be broken here:" in out


def test_a_later_run_replaces_a_row_but_a_run_that_could_not_be_made_does_not(
    tmp_path: Path,
) -> None:
    out = _render(
        tmp_path,
        _row("a", "disk", "red"),
        _row("a", "disk", "green", recovered="2 s"),
        _row("a", "disk", "empty"),
    )
    assert "| disk | a |  | 2 s |  | green | now |" in out


def test_a_pipe_in_what_was_said_does_not_break_the_table(tmp_path: Path) -> None:
    out = _render(tmp_path, _row("a", "disk", "red", says="one | two\nthree"))
    assert "one / two three" in out

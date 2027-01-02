"""LESSONS (item 17): what reviews sent back, read from a real hub schema, read only."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hub.db import migrate

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("lessons", ROOT / "scripts/lessons.py")
assert _spec and _spec.loader
lessons = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lessons)


def ago(days: float) -> str:
    return lessons.iso(datetime.now(UTC) - timedelta(days=days))


def add(db: sqlite3.Connection, card: str, title: str, *events: tuple[float, str, dict]) -> None:
    db.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,'r','lead','task',?,?)",
        (card, title, ago(30)),
    )
    db.execute(
        "INSERT INTO tasks(message_id, state, assignee_id, updated_at, team_id) VALUES (?,'review','eng1',?,'team-x')",
        (card, ago(0)),
    )
    for i, (days, action, detail) in enumerate(events):
        db.execute(
            "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,'eng2',?,?,?)",
            (f"{card}-{i}", ago(days), action, card, json.dumps(detail)),
        )


async def test_send_backs_become_proposals_and_first_passes_are_counted(tmp_path, capsys):
    path = tmp_path / "hub.db"
    await migrate.run(str(path))
    db = sqlite3.connect(path)
    back = "CHANGES: # Review of x\nJudged: @abc1234\nran: pytest => 0\nSome words.\nMUST: the check never looks."
    add(
        db,
        "c1",
        "Sent back, then fine",
        (2, "task.review.verdict", {"verdict": "CHANGES"}),
        (2, "task.stage", {"from": "review", "to": "working", "note": back}),
        (1, "task.review.verdict", {"verdict": "APPROVE"}),
    )
    add(db, "c2", "Passed at once", (1, "task.review.verdict", {"verdict": "APPROVE"}))
    add(db, "c3", "Last week", (9, "task.review.verdict", {"verdict": "APPROVE"}))
    late = {"state": "completed", "late": True, "note": "CHANGES: found after it shipped"}
    add(db, "c4", "Shipped, then a finding", (1, "task.note", late), (0.5, "task.note", late))
    db.commit()
    db.close()
    before = path.read_bytes()

    assert lessons.main(["--db", str(path), "--out", str(tmp_path / "out")]) == 0

    said = capsys.readouterr().out
    assert "kinds of what was sent back: not-named" in said
    assert "team-x: passed first review 1 of 2 (50%), the 7 days before 1 of 1 (100%)" in said
    [file] = (tmp_path / "out").iterdir()
    text = file.read_text()
    assert "## Sent back (2)" in text and "eng2 on eng1's work" in text
    assert (
        "> MUST: the check never looks.\n" in text
    )  # from the MUST on, without the recorded command
    assert "> found after it shipped\n" in text and "ran:" not in text
    assert file.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes() == before


def test_no_database_is_said_and_nothing_is_written(tmp_path, capsys):
    assert lessons.main(["--db", str(tmp_path / "none.db"), "--out", str(tmp_path / "out")]) == 2
    assert "no hub database" in capsys.readouterr().err and not (tmp_path / "out").exists()

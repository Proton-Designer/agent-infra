"""PLAN-NUMBERS 2: a reading is as old as the answer it came with, not as the redraw of the status line that saved it."""

import json
import os
import time
from datetime import UTC, datetime

from hub_teams import policies
from hub_teams.spec import Policies

HOUR = 3600.0


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat().replace("+00:00", "Z")


def reply(t: float, model: str = "claude-x") -> dict:
    return {"type": "assistant", "timestamp": iso(t), "message": {"model": model}}


def session(folder, sid, answers, five=None, week=None, drawn=None, age=0.0):
    """A session's status line file and its transcript. `drawn` = the redraw's own stamp; `age` = the file's age on disk."""
    now = time.time()
    transcript = folder / f"{sid}.jsonl"
    transcript.write_text("".join(json.dumps(e) + "\n" for e in answers))
    figures = {"five_hour": five, "seven_day": week}
    saved = folder / "statusline-sessions" / f"{sid}.json"
    saved.parent.mkdir(exist_ok=True)
    saved.write_text(
        json.dumps(
            {
                "captured_at": now if drawn is None else drawn,
                "transcript_path": str(transcript),
                "rate_limits": {
                    k: {"used_percentage": v, "resets_at": now + HOUR}
                    for k, v in figures.items()
                    if v is not None
                },
            }
        )
    )
    os.utime(saved, (now - age, now - age))
    return saved


def state(folder, five, at):
    f = folder / "usage-state.json"
    f.write_text(
        json.dumps({"captured_at": at, "rate_limits": {"five_hour": {"used_percentage": five}}})
    )
    return f


def test_a_redraw_does_not_make_an_old_figure_new(tmp_path):
    now = time.time()
    session(tmp_path, "idle", [reply(now - HOUR)], five=97, week=21)
    u = policies.read_usage(
        state(tmp_path, 97, now)
    )  # the file says "just now": it was only redrawn
    assert u is not None and u.five_hour_pct == 97 and u.weekly_pct == 21
    assert abs(u.captured_at - (now - HOUR)) < 1
    assert policies.usage_decision(u, Policies(), None, now).reason == "no fresh usage data"


def test_the_session_claude_answered_last_speaks_not_the_one_drawn_last(tmp_path):
    now = time.time()
    session(tmp_path, "worked", [reply(now - 60)], five=12, drawn=now - 30)
    session(tmp_path, "idle", [reply(now - 5 * HOUR)], five=97, drawn=now)
    u = policies.read_usage(state(tmp_path, 97, now))
    assert u is not None and u.five_hour_pct == 12 and abs(u.captured_at - (now - 60)) < 1


def test_an_api_error_line_is_no_answer(tmp_path):
    now = time.time()
    answers = [
        reply(now - HOUR),
        reply(now, "<synthetic>"),
        {"type": "user", "timestamp": iso(now)},
    ]
    session(tmp_path, "a", answers, five=50)
    u = policies.read_usage(tmp_path / "usage-state.json")
    assert u is not None and abs(u.captured_at - (now - HOUR)) < 1


def test_a_new_answer_moves_the_time_forward(tmp_path):
    now = time.time()
    session(tmp_path, "a", [reply(now - HOUR)], five=10)
    u = policies.read_usage(tmp_path / "usage-state.json")
    assert u is not None and u.captured_at < now - HOUR + 1
    session(tmp_path, "a", [reply(now - HOUR), reply(now - 5)], five=11)
    u = policies.read_usage(tmp_path / "usage-state.json")
    assert u is not None and u.five_hour_pct == 11 and abs(u.captured_at - (now - 5)) < 1


def test_unknown_when_the_recent_sessions_cannot_be_dated(tmp_path):
    """Never the shared file's figure then: its time is the redraw's."""
    now = time.time()
    session(tmp_path, "no-answer", [], five=40)
    session(tmp_path, "no-figure", [reply(now)])
    gone = session(tmp_path, "gone", [reply(now)], five=41)
    (tmp_path / "gone.jsonl").unlink()
    (gone.parent / "broken.json").write_text("not json")
    (gone.parent / "list.json").write_text("[]")
    assert policies.read_usage(state(tmp_path, 97, now)) is None


def test_without_recent_session_files_the_usage_file_speaks(tmp_path):
    now = time.time()
    f = state(tmp_path, 33, now - 10)
    u = policies.read_usage(f)  # no statusline-sessions folder: as before
    assert u is not None and u.five_hour_pct == 33 and u.captured_at == now - 10
    session(tmp_path, "old", [reply(now)], five=99, age=policies.SESSION_FILES_S + 60)
    assert policies.read_usage(f) == u
    assert policies.read_usage(tmp_path / "none" / "usage-state.json") is None

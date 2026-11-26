"""Is a member inside ONE foreground tool call for a long time? (TASK-214) Read from the tail of its own transcript: the last
`tool_use` with no `tool_result` yet. A call sent to the background does not count, nor does waiting for a person to answer.
Only the tool's name and the age leave this module: never its input."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

BLOCKED_S = 300.0
TAIL_BYTES = 400_000
WAITS_FOR_A_PERSON = frozenset({"AskUserQuestion", "ExitPlanMode"})


def _t(stamp: object) -> float | None:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def foreground_call(lines: list[str], now: float) -> tuple[str, float] | None:
    """(tool name, seconds) of the oldest unanswered foreground tool call of the main conversation, or None."""
    open_calls: dict[str, tuple[str, float]] = {}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # the first line of a tail is usually cut
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        message = row.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and row.get("type") == "user":
            open_calls.clear()  # a new prompt: whatever was open was interrupted
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                given = block.get("input")
                asked: dict = given if isinstance(given, dict) else {}
                started = _t(row.get("timestamp"))
                name = str(block.get("name") or "?")
                if (
                    started is not None
                    and not asked.get("run_in_background")
                    and name not in WAITS_FOR_A_PERSON
                ):
                    open_calls[str(block.get("id"))] = (name, started)
            elif block.get("type") == "tool_result":
                open_calls.pop(str(block.get("tool_use_id")), None)
    if not open_calls:
        return None
    name, started = min(open_calls.values(), key=lambda c: c[1])
    return name, max(now - started, 0.0)


def blocked_seconds(transcript: Path, now: float) -> int:
    """Seconds inside one foreground call when that is at least BLOCKED_S, else 0 (also when the file cannot be read)."""
    try:
        with transcript.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(f.tell() - TAIL_BYTES, 0))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0
    call = foreground_call(lines, now)
    return int(call[1]) if call and call[1] >= BLOCKED_S else 0

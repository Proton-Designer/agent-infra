"""Item 41: did a turn of a member end as a refusal of the model? Read from the tail of its own transcript. The one sign that counts is
the API's own: an assistant message with `stop_reason: "refusal"` (platform.claude.com, "Refusals and fallback"). Claude declining in
its own words has no such sign and is not noticed: words are never read for it.

Claude Code can answer a refused request with another Claude model in the same turn. Then an ordinary reply follows, the turn did not
end as a refusal, and nothing is told.

Only the time, the model's name and the kind leave this module, each held to a fixed form: no word of the conversation can."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub_teams.blocked import TAIL_BYTES

# the API's refusal categories; more can be added there, and such a one is "other" here
KINDS = frozenset(
    {"cyber", "cryptanalysis", "bio", "frontier_llm", "reasoning_extraction", "general_harms"}
)
MODEL = re.compile(r"claude-[a-z0-9.-]{1,60}(\[1m\])?")
TOLD = 5  # the newest ones of a report


def _time(stamp: object) -> str | None:
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _kind(message: dict[str, Any]) -> str:
    details = message.get("stop_details")
    given = details.get("category") if isinstance(details, dict) else None
    if given is None:
        return "not_said"
    return given if isinstance(given, str) and given in KINDS else "other"


def _is_prompt(row: dict[str, Any]) -> bool:
    """A new prompt, so the turn before it is over; not a tool's result and not a line Claude Code adds itself."""
    if row.get("type") != "user" or row.get("isMeta"):
        return False
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return isinstance(content, str)


def ended(lines: list[str], idle: bool) -> list[dict[str, str]]:
    """[{at, model, kind}] of the turns that ended as a refusal, oldest first. `idle`: the member is not at work, so the last turn in
    the file is over too."""
    out: list[dict[str, str]] = []
    open_: dict[str, str] | None = None
    model = "unknown"
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # the first line of a tail is usually cut
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        if _is_prompt(row):
            if open_:
                out.append(open_)
            open_ = None
            continue
        message = row.get("message")
        if row.get("type") != "assistant" or not isinstance(message, dict):
            continue
        named = message.get("model")
        if isinstance(named, str) and MODEL.fullmatch(named):
            model = named
        at = _time(row.get("timestamp"))
        refused = message.get("stop_reason") == "refusal" and at is not None
        open_ = {"at": at, "model": model, "kind": _kind(message)} if refused and at else None
    if open_ and idle:
        out.append(open_)
    return out[-TOLD:]


def of(transcript: Path | None, idle: bool) -> list[dict[str, str]]:
    if transcript is None:
        return []
    try:
        with transcript.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(f.tell() - TAIL_BYTES, 0))
            tail = f.read()
    except OSError:
        return []
    if b'"refusal"' not in tail:  # nearly always: nothing is parsed
        return []
    return ended(tail.decode("utf-8", "replace").splitlines(), idle)

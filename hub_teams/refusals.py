"""Item 41: did a turn of a member end as a refusal of the model? Read from the tail of its own transcript. The one sign that counts is
the API's own: an assistant message with `stop_reason: "refusal"` (platform.claude.com, "Refusals and fallback"). Claude declining in
its own words has no such sign and is not noticed: words are never read for it.

Claude Code can answer a refused request with another Claude model in the same turn. Then an ordinary reply follows, the turn did not
end as a refusal, and nothing is told. It can also ask again and be refused again: of several refusals in one turn the WORST kind is
told, not the last one, and a turn whose beginning cannot be read counts as a kind that is not known. What may be given to another
model hangs on the kind, so what is not certain is never told as harmless.

Only the time, the model's name and the kind leave this module, each held to a fixed form: no word of the conversation can."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from hub_teams.blocked import TAIL_BYTES

# the API's refusal categories; more can be added there, and such a one is "other" here
KINDS = frozenset(
    {"cyber", "cryptanalysis", "bio", "frontier_llm", "reasoning_extraction", "general_harms"}
)
MODEL = re.compile(r"claude-[a-z0-9.-]{1,60}(\[1m\])?")
TOLD = 20  # the newest ones of a report
WHOLE_BYTES = 32_000_000  # read back this far when the tail holds a refusal: a turn can be longer than the tail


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


def _worst(a: str | None, b: str) -> str:
    """Of two refusals in one turn: harmful content before all, then whatever is not plainly `cyber`; of two alike the later one."""
    rank = {"general_harms": 2, "cyber": 0}
    return b if a is None or rank.get(b, 1) >= rank.get(a, 1) else a


def _is_prompt(row: dict[str, Any]) -> bool:
    """A new prompt, so the turn before it is over; not a tool's result and not a line Claude Code adds itself."""
    if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary"):
        return False
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return isinstance(content, str)


def ended(lines: list[str], idle: bool, whole: bool = True) -> list[dict[str, Any]]:
    """[{at, model, kind}] of the turns that ended as a refusal, oldest first; `over: True` with it when the model has answered in a
    later turn. `idle`: the member is not at work, so the last turn in the file is over too. `whole`: these lines begin where the
    conversation does."""
    out: list[dict[str, Any]] = []
    open_: dict[str, Any] | None = None
    model = "unknown"
    worst: str | None = None if whole else "other"  # of this turn, also when it went on after it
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
            open_ = worst = None
            continue
        message = row.get("message")
        if row.get("type") != "assistant" or not isinstance(message, dict):
            continue
        named = message.get("model")
        if isinstance(named, str) and MODEL.fullmatch(named):
            model = named
        if message.get("stop_reason") == "refusal":
            worst = _worst(worst, _kind(message))
            at = _time(row.get("timestamp"))
            open_ = {"at": at, "model": model, "kind": worst} if at else None
            continue
        open_ = None
        if not row.get("error") and not row.get("isApiErrorMessage"):
            for told in out:
                told["over"] = True
    if open_ and idle:
        out.append(open_)
    return out[-TOLD:]


def _read(transcript: Path, back: int) -> tuple[bytes, bool]:
    with transcript.open("rb") as f:
        start = max(f.seek(0, 2) - back, 0)
        f.seek(start)
        return f.read(), start == 0


@lru_cache(
    maxsize=64
)  # a member that is idle after a refusal is asked about with every report: its file is read once
def _of(transcript: Path, size: int, changed: int, idle: bool) -> tuple[dict[str, Any], ...]:
    tail, whole = _read(transcript, TAIL_BYTES)
    if b'"refusal"' not in tail:  # nearly always: nothing is parsed
        return ()
    if not whole:
        tail, whole = _read(transcript, WHOLE_BYTES)
    return tuple(ended(tail.decode("utf-8", "replace").splitlines(), idle, whole))


def of(transcript: Path | None, idle: bool) -> list[dict[str, Any]]:
    if transcript is None:
        return []
    try:
        now = transcript.stat()
        return [dict(x) for x in _of(transcript, now.st_size, now.st_mtime_ns, idle)]
    except OSError:
        return []

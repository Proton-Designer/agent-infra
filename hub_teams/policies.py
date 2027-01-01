"""Pure policy decisions for the team supervisor (docs/80-agent-teams.md §5; mirrors the overnight-session skill: compaction.md,
unattended.md §3). No I/O except reading transcripts and the usage files, so every rule is unit-testable with fixed inputs."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from hub_teams.spec import Member, Policies

T = TypeVar("T")

DEFAULT_WINDOW = 200_000
HARD_PCT = 70  # "should never happen": compact right after the current step whatever the policy says (unless compaction is off)
COOLDOWN_S = 600  # never compact/rotate the same member twice within 10 minutes
BUSY_RE = re.compile(r"esc to interrupt|Compacting|…\s+\(|queued messages", re.I)


# ---------------------------------------------------------------------------- context and pane state
def context_from_lines(lines: list[str]) -> tuple[int, str]:
    """(context size, model) from the LAST real non-sidechain assistant message in these transcript lines: input + cache tokens, what the
    statusline shows. Claude Code also writes `<synthetic>` assistant lines with all-zero usage (an API error, an interrupted turn): they
    carry no context figure, so they are skipped and the walk goes on to the last real reply. (0, "") when there is none."""
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        m = e.get("message") or {}
        u = m.get("usage")
        if e.get("type") == "assistant" and isinstance(u, dict) and not e.get("isSidechain"):
            ctx = sum(
                int(u.get(k) or 0)
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            )
            model = str(m.get("model") or "")
            if ctx <= 0 or model.startswith("<"):
                continue  # a synthetic / zero-usage line: not a measurement
            return ctx, model
    return 0, ""


TAIL_START_BYTES = (
    256 * 1024
)  # SUPERVISOR-MEM: the newest reply is at the END of a transcript: read from there backwards,
TAIL_MAX_BYTES = (
    16 * 1024 * 1024
)  # never the whole file (they reach 300 MB: read_text + splitlines was 1.9 GB of Python memory per read)
_memo: dict[
    str, tuple[int, int, int, tuple[int, str]]
] = {}  # path -> (mtime_ns, size, inode, answer): an unchanged transcript is not read again
_answers: dict[str, tuple[int, int, int, float]] = {}  # the same, for answered_at
MEMO_MAX = 256


def _tail_lines(path: Path, nbytes: int, size: int) -> list[str]:
    with path.open("rb") as f:
        f.seek(max(0, size - nbytes))
        data = f.read(nbytes)
    lines = data.decode("utf-8", errors="ignore").splitlines()
    return lines[1:] if size > nbytes and lines else lines  # the first line is cut in the middle


def _from_tail(  # noqa: UP047  typeonce.py imports this module under the system's Python 3.9
    path: Path, parse: Callable[[list[str]], T], memo: dict, nothing: T
) -> T:
    """What `parse` finds at the end of a transcript. The tail grows (x4, up to TAIL_MAX_BYTES) only while it holds nothing; an
    unchanged file (same mtime and size) answers from memory."""
    try:
        st = path.stat()
    except OSError:
        return nothing
    key, mark = str(path), (st.st_mtime_ns, st.st_size, st.st_ino)
    hit = memo.get(key)
    if hit and hit[:3] == mark:  # a replaced file (same size, same mtime) is another file
        return hit[3]
    answer, n = nothing, TAIL_START_BYTES
    try:
        while True:
            answer = parse(_tail_lines(path, n, st.st_size))
            if answer != nothing or n >= min(st.st_size, TAIL_MAX_BYTES):
                break
            n *= 4
    except OSError:
        return nothing
    if len(memo) >= MEMO_MAX:
        memo.clear()
    memo[key] = (*mark, answer)
    return answer


def context_tokens(transcript: Path) -> tuple[int, str]:
    """(context size, model) of a transcript file, from its tail: the last real assistant reply."""
    return _from_tail(transcript, context_from_lines, _memo, (0, ""))


def answer_time_from_lines(lines: list[str]) -> float:
    """When Claude last answered, as epoch seconds; 0 when these lines do not say. A `<synthetic>` line (an API error) is no answer."""
    for line in reversed(lines):
        try:
            e = json.loads(line)
            if e.get("type") != "assistant" or str(e["message"]["model"]).startswith("<"):
                continue
            return datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return 0.0


def answered_at(transcript: Path) -> float:
    return _from_tail(transcript, answer_time_from_lines, _answers, 0.0)


# THE one table of model -> real context window (TASK-194), shared by the supervisor and by hub_channel's self-report. Checked against
# the Claude docs (models overview / context windows, 2026-11): the 5.x family (Fable, Opus, Sonnet, Haiku 5.x) has a 1M window; a `[1m]`
# or `-1m` suffix means the 1M beta of an older model; Haiku 4.5, Sonnet 4.5 (without 1M), Opus 4.5 and older are 200k. ANY other model id
# is unknown (None): never guessed (TASK-175 showed 147% from an assumed 200k).
ONE_M = re.compile(r"\[1m\]|-1m\b|^claude-(opus|sonnet|fable|haiku)-5(?:[-.]|$)", re.I)
TWO_HUNDRED_K = re.compile(
    r"^claude-(?:(?:haiku|sonnet|opus)-4(?:-[0-5])?|haiku-4-5|3-(?:5|7)-(?:haiku|sonnet)|3-(?:opus|haiku|sonnet))(?:-\d{8})?$",
    re.I,
)
CTX_RE = re.compile(r"ctx (\d{1,3})%")
WINDOW_ENV = (
    "AGENT_CTX_WINDOW",
    "TEAM_CTX_WINDOW",
)  # an operator override: every model gets this window


def window_for(model: str) -> int | None:
    """The model's real context window, or None when it is not known."""
    for name in WINDOW_ENV:
        env = os.environ.get(name)
        if env and env.isdigit() and int(env) > 0:
            return int(env)
    m = (model or "").strip()
    if ONE_M.search(m):
        return 1_000_000
    if TWO_HUNDRED_K.match(m):
        return 200_000
    return None


def context_pct(transcript: Path) -> float | None:
    """From the transcript: tokens over the model's real window; None when the window is unknown or the transcript has no usage."""
    tokens, model = context_tokens(transcript)
    win = window_for(model)
    if not tokens or win is None:
        return None
    return round(100.0 * tokens / win, 1)


def statusline_pct(pane_text: str) -> float | None:
    """The status line's own `ctx NN%` (authoritative: Claude Code knows the real window), or None when the pane does not show it."""
    found = CTX_RE.findall(pane_text or "")
    return float(found[-1]) if found else None


def pane_busy(pane_text: str) -> bool:
    """Mid-turn when the last 12 non-blank lines show a spinner/interrupt hint (a tall pane has blank rows below the content)."""
    lines = [ln for ln in pane_text.splitlines() if ln.strip()]
    return bool(BUSY_RE.search("\n".join(lines[-12:])))


def pane_compacting(pane_text: str) -> bool:
    return "Compacting" in "\n".join(pane_text.splitlines()[-12:])


# ---------------------------------------------------------------------------- compaction
@dataclass(frozen=True)
class Action:
    kind: str  # none | compact | rotate
    reason: str


def compaction_decision(
    m: Member,
    pct: float,
    idle: bool,
    pol: Policies,
    now: float,
    last: float,
    another_compacting: bool,
) -> Action:
    """§5: lead and members have separate rules. `compact` = checkpoint (RESUME_PLAN) then /compact; `rotate` = checkpoint then /clear
    (SessionStart reloads the charter). Never mid-step (idle required), never two members at once (stagger), 10-minute cooldown."""
    mode = "rotate" if pol.compaction_mode == "rotate" else "compact"
    if m.is_lead:
        rule, threshold = pol.compaction_lead, pol.compaction_lead_pct
    else:
        rule, threshold = pol.compaction_members, pol.compaction_members_pct
    if rule == "off":
        return Action("none", "compaction off")
    if now - last < COOLDOWN_S:
        return Action("none", "compacted <10 min ago")
    if (
        rule == "lead"
    ):  # the lead decides for its members; the supervisor only guards the emergency level
        threshold = max(threshold, HARD_PCT)
    if rule == "boundary":
        threshold = 40
    if pct < threshold:
        return Action("none", "below threshold")
    if not idle:
        return Action("none", f"{pct:.0f}% >= {threshold}%, waiting for the step to finish")
    if another_compacting:
        return Action("none", "another member is compacting (stagger)")
    return Action(mode, f"{pct:.0f}% >= {threshold}% at idle")


# ---------------------------------------------------------------------------- usage (5-hour window, weekly)
SESSION_FILES_S = (
    6 * 3600
)  # a status line file not written for longer holds no answer any reader still takes


@dataclass(frozen=True)
class Usage:
    five_hour_pct: float | None
    five_hour_resets_at: float | None
    weekly_pct: float | None
    weekly_resets_at: float | None
    captured_at: float


def _usage_of(d: dict) -> Usage:
    """The figures of a status line's JSON, or of the usage file, as stamped."""
    rl = d.get("rate_limits") or {}

    def f(win: str, key: str) -> float | None:
        v = (rl.get(win) or {}).get(key)
        return float(v) if isinstance(v, (int, float)) else None

    return Usage(
        f("five_hour", "used_percentage"),
        f("five_hour", "resets_at"),
        f("seven_day", "used_percentage"),
        f("seven_day", "resets_at"),
        float(d.get("captured_at") or 0),
    )


def _session_usage(path: Path) -> Usage | None:
    """One session's figures, dated by the answer they came with. None when it has none or its answer cannot be dated."""
    try:
        d = json.loads(path.read_bytes())
        u, answered = _usage_of(d), answered_at(Path(d["transcript_path"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not answered or (u.five_hour_pct is None and u.weekly_pct is None):
        return None
    return replace(u, captured_at=min(u.captured_at, answered))


def read_usage(path: Path) -> Usage | None:
    """The figures of one Claude account, dated by the answer they came with. None when unknown (never guess).

    `path` is the account's usage-state.json (`capture-usage-statusline.sh`). A status line redraws without a new answer and stamps
    the time of the redraw, and whichever session draws last overwrites that file: old figures looked new. So where the account also
    keeps `statusline-sessions/` beside it, the session Claude answered last speaks, with the time of that answer."""
    recent = []
    for f in (path.parent / "statusline-sessions").glob("*.json"):
        try:
            if time.time() - f.stat().st_mtime <= SESSION_FILES_S:
                recent.append(f)
        except OSError:
            continue
    if recent:
        found = [u for f in recent if (u := _session_usage(f))]
        return max(found, key=lambda u: u.captured_at, default=None)
    try:
        return _usage_of(json.loads(path.read_text()))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


@dataclass(frozen=True)
class UsageAction:
    kind: str  # none | pause | resume
    reason: str
    resume_at: float = 0.0


STALE_USAGE_S = 900  # an answer older than this says nothing about now


def usage_decision(u: Usage | None, pol: Policies, paused: dict | None, now: float) -> UsageAction:
    """§5: pause at N% of the 5-hour window, resume 60 s after its reset; the weekly guard stops new work until the weekly reset.
    `paused` is the supervisor's saved pause record ({reason, resume_at}) or None."""
    if paused:
        if now >= float(paused.get("resume_at") or 0) > 0:
            return UsageAction("resume", f"{paused.get('reason', 'usage')} window reset")
        return UsageAction("none", "paused, waiting for the reset")
    if u is None or now - u.captured_at > STALE_USAGE_S:
        return UsageAction("none", "no fresh usage data")
    if pol.usage_monitor and u.five_hour_pct is not None and u.five_hour_pct >= pol.usage_pct:
        resets = u.five_hour_resets_at or (now + 3600)
        return UsageAction(
            "pause",
            f"5h window at {u.five_hour_pct:.0f}% >= {pol.usage_pct}%",
            resume_at=resets + 60,
        )
    if pol.weekly_guard_pct and u.weekly_pct is not None and u.weekly_pct >= pol.weekly_guard_pct:
        resets = u.weekly_resets_at or (now + 86400)
        return UsageAction(
            "pause",
            f"weekly limit at {u.weekly_pct:.0f}% >= {pol.weekly_guard_pct}%",
            resume_at=resets + 60,
        )
    return UsageAction("none", "ok")


# ---------------------------------------------------------------------------- quiet hours / hard stop / busy cap
def in_quiet_hours(spec: str, now: float) -> bool:
    a, b = spec.split("-")
    t = time.localtime(now)
    cur = t.tm_hour * 60 + t.tm_min
    s = int(a[:2]) * 60 + int(a[3:])
    e = int(b[:2]) * 60 + int(b[3:])
    if s == e:  # start == end is "no quiet hours": never quiet
        return False
    return s <= cur < e if s <= e else (cur >= s or cur < e)


def past_hard_stop(spec: str, now: float) -> bool:
    if not spec:
        return False
    try:
        return now >= time.mktime(time.strptime(spec, "%Y-%m-%dT%H:%M"))
    except ValueError:
        return False


def busy_allowed(pol: Policies, busy_now: int) -> bool:
    return pol.max_busy == 0 or busy_now < pol.max_busy

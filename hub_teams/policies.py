"""Pure policy decisions for the team supervisor (docs/80-agent-teams.md §5; mirrors the overnight-session skill: compaction.md,
unattended.md §3). No I/O except reading a transcript or the usage file, so every rule is unit-testable with fixed inputs."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from hub_teams.spec import Member, Policies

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
MEMO_MAX = 256


def _tail_lines(path: Path, nbytes: int, size: int) -> list[str]:
    with path.open("rb") as f:
        f.seek(max(0, size - nbytes))
        data = f.read(nbytes)
    lines = data.decode("utf-8", errors="ignore").splitlines()
    return lines[1:] if size > nbytes and lines else lines  # the first line is cut in the middle


def context_tokens(transcript: Path) -> tuple[int, str]:
    """(context size, model) of a transcript file, from its tail: the last real assistant reply. The tail grows (x4, up to TAIL_MAX_BYTES)
    only while it holds no real reply; an unchanged file (same mtime and size) answers from memory."""
    try:
        st = transcript.stat()
    except OSError:
        return 0, ""
    key = str(transcript)
    hit = _memo.get(key)
    if hit and hit[:3] == (
        st.st_mtime_ns,
        st.st_size,
        st.st_ino,
    ):  # a replaced file (same size, same mtime) is another file
        return hit[3]
    answer, n = (0, ""), TAIL_START_BYTES
    try:
        while True:
            answer = context_from_lines(_tail_lines(transcript, n, st.st_size))
            if answer[0] or n >= min(st.st_size, TAIL_MAX_BYTES):
                break
            n *= 4
    except OSError:
        return 0, ""
    if len(_memo) >= MEMO_MAX:
        _memo.clear()
    _memo[key] = (st.st_mtime_ns, st.st_size, st.st_ino, answer)
    return answer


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
@dataclass(frozen=True)
class Usage:
    five_hour_pct: float | None
    five_hour_resets_at: float | None
    weekly_pct: float | None
    weekly_resets_at: float | None
    captured_at: float


def read_usage(path: Path) -> Usage | None:
    """The file `capture-usage-statusline.sh` writes (`~/.claude/usage-state.json`). None when missing/unreadable (never guess)."""
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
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


@dataclass(frozen=True)
class UsageAction:
    kind: str  # none | pause | resume
    reason: str
    resume_at: float = 0.0


STALE_USAGE_S = 900  # a usage file older than this says nothing about now (statusline only refreshes while a session renders)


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

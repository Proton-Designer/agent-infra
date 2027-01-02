"""RESOURCE-MANAGER step 3, refresh: what has grown too big, and may it be restarted now? It writes the answer and restarts
nothing; nothing here can. Switched on (control.py), the supervisor acts by the rules of renew.py, and this stops saying what it
would do for the teams that joined.

A member's session is a candidate once its claude holds SESSION_BYTES. The line rests on one evening's readings (31 Dec 2026):
sessions 18 h old held 171 to 176 MB, 4 days 343 to 398, 9 days 546 to 589, and the lead's earlier 160 at 16 h, 340 at 4 days,
530 at 9. Age and size go together there; why is not proven. The history keeps each session's size so the line can be redrawn.

A candidate stays awake for any ONE of these: its window cannot be read; a turn, a compaction, a question or typed text on its
screen; a command of its own still running; a queued or running `agent-job`; a timer it set; a word in its conversation or
from a helper agent in the last QUIET_S; no conversation to resume. What the hub alone knows (a question put to Ayman) is not
asked: a restart keeps the conversation and the answer is rung later.

Our own services are candidates over SERVICE_BYTES (they held under 200 MB each that evening), one at a time, never while a
release runs. macOS's file watching is only named: restarting it needs sudo. Jarvis is never a candidate."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from hub_teams import identity, jobs, launcher, screen
from hub_teams.registry import Registry, state_dir
from hub_teams.resources import control, owners, store
from hub_teams.tmuxio import SERVERS_FILE, Tmux

MB = 1024**2
SESSION_BYTES = 450 * MB
FRESH_BYTES = 175 * MB  # what a young session holds: the rest is what a restart would give back
SERVICE_BYTES = 600 * MB
SERVICE_USUAL_BYTES = 200 * MB
SERVICES = ("hub", "hub-node", "brain-mcp", "brain-indexer", "librarian", "team-supervisor")
FSEVENTS_BYTES = 5 * 1024**3  # as hub/machine_memory.py
QUIET_S = 900.0
SLEEP_QUIET_S = 3600.0  # RM-6: idle this long before a member would sleep
AGAIN_S = 86400.0  # the same thing is put in "what it did" once a day
NOTE_S = 600.0  # an unchanged verdict is written to the practice log this often
LATE_S = (
    600.0  # a one-shot timer counts this long past its time: it fires when the session is next idle
)
RECURRING_S = (
    31 * 86400.0
)  # a repeating job expires 30 days after it was made (Claude Code, scheduled tasks)
TIMER_TOOLS = ('"ScheduleWakeup"', '"CronCreate"', '"CronDelete"')
LOG, STATE = "refresh.jsonl", "refresh_state.json"
SCREEN = {
    "footer": "its screen is not a plain empty prompt", "busy": "a turn is running", "compacting": "it is compacting",
    "dialog": "a question is on its screen",
          "input_not_empty": "something is typed in its input box"}  # fmt: skip


@dataclass(frozen=True)
class Candidate:
    agent: str
    session: str  # tmux
    window: str
    pid: int
    bytes: int
    age_s: float
    member_dir: Path
    spec_sid: str
    acts: bool = (
        False  # refresh is on for its team: no "would refresh" line beside what is really done
    )


def tmux_bin() -> str:
    return shutil.which("tmux") or "/opt/homebrew/bin/tmux"


def _tmux(session: str, *args: str) -> str:
    try:
        server = Tmux(servers=state_dir() / SERVERS_FILE).at(session)  # a team may have its own
        r = subprocess.run([tmux_bin(), *server, *args], capture_output=True, text=True, errors="replace", timeout=10, check=False)  # fmt: skip
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return r.stdout if r.returncode == 0 else ""


def pane_pid(session: str, window: str) -> int | None:
    got = _tmux(
        session, "display-message", "-p", "-t", f"={session}:={window}", "#{pane_pid}"
    ).strip()
    return int(got) if got.isdigit() else None


def pane_text(session: str, window: str) -> str:
    """The screen with its faint hint text removed ("" when it cannot be read)."""
    styled = _tmux(session, "capture-pane", "-e", "-p", "-t", f"={session}:={window}", "-S", "-40")
    return identity.without_dim(styled)


def members(
    state: Path, procs: list[owners.Proc], pid_of: Callable[[str, str], int | None] = pane_pid
) -> list[Candidate]:
    """Every running team member whose claude was found, with what it holds."""
    reg = Registry(state)
    out = []
    for slug in reg.slugs():
        loaded = reg.load(slug)
        if loaded is None or loaded[1] != "running":
            continue
        spec = loaded[0]
        for m in spec.members:
            if m.agent_id.startswith("jarvis"):
                continue
            claude = identity.claude_under(procs, pid_of(spec.tmux_session, m.window))  # type: ignore[arg-type]
            if claude is None:
                continue
            held = next(p for p in procs if p.pid == claude.pid)
            out.append(Candidate(m.agent_id, spec.tmux_session, m.window, held.pid, held.bytes, held.age_s, launcher.member_dir(spec, m), m.session_id,
                                 control.on_for(state, "refresh", slug, spec.lead.agent_id) and m is not spec.lead))  # fmt: skip
    return out


def transcript_of(home: Path, sid: str) -> Path | None:
    """The conversation, whichever account's folder holds it: the newest."""
    hits = [p for p in home.glob(f".claude*/projects/*/{sid}.jsonl")]
    return max(hits, key=lambda p: p.stat().st_mtime, default=None)


def _stamp(record: dict[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(str(record["timestamp"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return None


def _records(lines: Iterable[str]) -> Iterable[dict[str, Any]]:
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict):
            yield o


_words: dict[
    str, tuple[tuple[int, int], float | None]
] = {}  # path -> (size and mtime, its last word)


def _last_in(transcript: Path) -> float | None:
    with transcript.open("rb") as f:
        f.seek(max(0, f.seek(0, os.SEEK_END) - 2_000_000))
        tail = f.read().decode(errors="replace").splitlines()
    said = [
        t for o in _records(tail) if o.get("type") in ("user", "assistant") and (t := _stamp(o))
    ]
    return max(said, default=None)


def last_word(transcript: Path) -> float | None:
    """When the conversation or one of its helper agents last said something."""
    st = transcript.stat()
    stamp = (st.st_size, st.st_mtime_ns)
    known = _words.get(str(transcript))
    if known is None or known[0] != stamp:
        known = _words[str(transcript)] = (stamp, _last_in(transcript))
    helpers = transcript.with_suffix("") / "subagents"
    said = [p.stat().st_mtime for p in helpers.glob("**/*.jsonl")] if helpers.is_dir() else []
    return max([*said, *([known[1]] if known[1] is not None else [])], default=None)


_timers: dict[
    str, tuple[tuple[int, int], tuple[float, float, float]]
] = {}  # path -> (size and mtime, what `_timers_in` found)


def _timers_in(transcript: Path) -> tuple[float, float, float]:
    """(when the pending wake-up was set, until when it counts, until when the last scheduled cron counts); 0 = none. A time that
    cannot be told counts for ever: better a member held than one closed that waits for its timer."""
    wake = (0.0, 0.0)
    crons: dict[str, tuple[str | None, float, float | None]] = {}  # call -> (job id, counts until, made)  # fmt: skip
    deleting: dict[str, tuple[str, tuple[str | None, float, float | None]]] = {}
    waiting: set[str] = set()  # CronCreate and CronDelete calls whose result is still to come
    with transcript.open(errors="replace") as f:
        marked = (line for line in f if any(n in line for n in TIMER_TOOLS) or ('"tool_result"' in line and any(i in line for i in waiting)))  # fmt: skip
        for n, o in enumerate(_records(marked)):
            if (kind := o.get("type")) not in ("assistant", "user"):  # copies of requests too
                continue
            content = (o.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if kind == "user" and b.get("type") == "tool_result":
                    call = str(b.get("tool_use_id"))
                    if call not in waiting:
                        continue
                    waiting.discard(call)
                    gone = deleting.pop(call, None)
                    if b.get("is_error"):
                        if gone:  # not removed after all
                            crons[gone[0]] = gone[1]
                        else:  # never made
                            crons.pop(call, None)
                    elif call in crons:
                        crons[call] = _cron_as_told(crons[call], o.get("toolUseResult"))
                    continue
                if kind != "assistant" or b.get("type") != "tool_use":
                    continue
                name, args = b.get("name"), b.get("input") or {}
                call, at = str(b.get("id") or f"#{n}"), _stamp(o)
                if name == "CronCreate":
                    again = args.get("recurring") is not False
                    crons[call] = (None, at + RECURRING_S if again and at else math.inf, at)
                    waiting.add(call)
                elif name == "CronDelete":
                    ids = {v[0]: k for k, v in crons.items()}
                    # a job whose id no result told is the one meant when no id matches
                    if (key := ids.get(args.get("id"), ids.get(None))) is not None:
                        deleting[call] = (key, crons.pop(key))
                        waiting.add(call)
                elif name == "ScheduleWakeup":
                    delay = args.get("delaySeconds")
                    if args.get("stop") or not isinstance(delay, int | float):
                        wake = (0.0, 0.0)
                    else:
                        wake = (at, at + float(delay) + LATE_S) if at else (math.inf, math.inf)
    return (*wake, max((until for _, until, _ in crons.values()), default=0.0))


def _cron_as_told(cron: tuple[str | None, float, float | None], result: Any) -> tuple[str | None, float, float | None]:  # fmt: skip
    """A scheduled cron with what its CronCreate answered: its id, and for a one-shot the time it fires."""
    if not isinstance(result, dict):
        return cron
    _, until, made = cron
    if result.get("recurring") is False:
        fire = result.get("nextFireAt")
        until = fire / 1000 + LATE_S if isinstance(fire, int | float) else math.inf
    elif result.get("recurring") is True:
        until = made + RECURRING_S if made else math.inf
    ident = result.get("id")
    return (ident if isinstance(ident, str) else None), until, made


def timer_set(transcript: Path, now: float, started: float | None = None) -> bool:
    """A wake-up or a scheduled job still to come: a restart or a sleep could lose it. A one-shot counts until its time is past,
    a repeating job until it is removed or expires. Scheduled jobs outlive a restart (`--resume` brings them back), so when the
    process started says nothing about them; a self-paced wake-up does not, so one set before `started` is gone. A conversation
    can be hundreds of MB, so one that did not change is not read again."""
    st = transcript.stat()
    stamp = (st.st_size, st.st_mtime_ns)
    known = _timers.get(str(transcript))
    if known is None or known[0] != stamp:
        known = _timers[str(transcript)] = (stamp, _timers_in(transcript))
    woke, until, crons_until = known[1]
    return now < crons_until or (now < until and (started is None or woke >= started - 60))


def queued_jobs(folder: Path) -> set[str]:
    """Who has an `agent-job` waiting or running."""
    out = set()
    for f in [*folder.glob("*.holder"), *folder.glob("*.queue/*")]:
        try:
            d = json.loads(f.read_text())
            if jobs.proc_info(int(d["pid"])) is not None:
                out.add(str(d["who"]))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def releasing(folder: Path) -> bool:
    try:
        return (
            jobs.proc_info(int(json.loads((folder / "deploy.holder").read_text())["pid"]))
            is not None
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def command_running(procs: Sequence[owners.Proc | identity.Proc], pid: int) -> bool:
    """A shell Claude Code started for a command (foreground, background or a monitor) is still there."""
    kids: dict[int, list[owners.Proc | identity.Proc]] = {}
    for p in procs:
        kids.setdefault(p.ppid, []).append(p)
    todo, seen = [pid], set()
    while todo:
        x = todo.pop()
        for k in kids.get(x, []):
            if "shell-snapshots/snapshot-" in k.command:
                return True
            if k.pid not in seen:
                seen.add(k.pid)
                todo.append(k.pid)
    return False


BLOCKED = {
    "busy": "turn",
    "compacting": "compacting",
    "dialog": "question",
    "input_not_empty": "typed",
    "footer": "footer",
}  # screen -> code


def bare_prompt(screen_text: str) -> bool:
    """The input box shows nothing typed, whatever the footer under it says (with a shell of its own running, auto mode's footer
    is one `screen.blocker` does not know, and it calls the empty box typed in)."""
    lines = [s for line in screen_text.splitlines() if (s := line.strip())]
    return any(a == "❯" and b.startswith("─") for a, b in zip(lines, lines[1:], strict=False))


def footer_counts(screen_text: str) -> bool:
    """Claude Code's footer counts something of the session's own ("1 shell · ↓ to manage"). It may be typed into then, but a
    restart or sleep would lose what is counted, also when `command_running` does not see it."""
    lines = [s for line in screen_text.splitlines() if (s := line.strip())]
    return any("↓ to manage" in line for line in lines[-3:])


def held(
    c: Candidate,
    screen_text: str,
    procs: Sequence[owners.Proc | identity.Proc],
    busy_jobs: set[str],
    transcript: Path | None,
    now: float,
    quiet_s: float = QUIET_S,
) -> tuple[list[tuple[str, str]], float | None]:
    """(what holds this member as (code, words), how long its conversation has been still)."""
    why: list[tuple[str, str]] = []
    quiet = None
    if not screen_text.strip():
        why.append(("window", "its window could not be read"))
    elif blocked := screen.blocker(screen_text):
        if blocked == "input_not_empty" and bare_prompt(screen_text):
            blocked = "footer"  # still held: what the footer counts may be lost
        why.append(
            (
                BLOCKED.get(blocked, "screen"),
                SCREEN.get(blocked, f"its screen is blocked ({blocked})"),
            )
        )
    elif footer_counts(screen_text):
        why.append(("footer", SCREEN["footer"]))
    if command_running(procs, c.pid):
        why.append(("command", "a command of its own is still running"))
    if c.agent in busy_jobs:
        why.append(("job", "it has a job queued or running"))
    if transcript is None:
        why.append(("noresume", "its conversation was not found, so it could not be resumed"))
    else:
        said = last_word(transcript)
        quiet = None if said is None else max(0.0, now - said)
        if quiet is None or quiet < quiet_s:
            why.append(("talk", f"its conversation moved in the last {quiet_s / 60:.0f} minutes"))
        elif timer_set(transcript, now, now - c.age_s):
            why.append(("timer", "it has a timer set"))
    return why, quiet


def awake(
    c: Candidate,
    screen_text: str,
    procs: list[owners.Proc],
    busy_jobs: set[str],
    transcript: Path | None,
    now: float,
) -> list[str]:
    """Why this member must not be restarted now; [] when nothing holds it."""
    return [words for _, words in held(c, screen_text, procs, busy_jobs, transcript, now)[0]]


class Refresh:
    """Looks once a minute. Writes `refresh.jsonl` (each candidate's verdict, to be checked by hand) and, once a day for each,
    a practice line in `did.jsonl` (what the panel shows)."""

    def __init__(self, state: Path, home: Path | None = None) -> None:
        self.state, self.home = state, home or Path.home()
        self.screen: Callable[[str, str], str] = pane_text
        self.members: Callable[[Path, list[owners.Proc]], list[Candidate]] = members
        self.jobs: Callable[[], set[str]] = lambda: queued_jobs(jobs.state_dir())
        self.releasing: Callable[[], bool] = lambda: releasing(jobs.state_dir())
        self.noted: dict[str, tuple[str, float]] = {}
        self.sizes: dict[str, list[int]] = {}  # member -> [MB, age in hours], for the history
        # RM-6: what this machine holds against each member sleeping, for the hub
        self.facts: list[dict[str, Any]] = []

    def look(self, now: float, procs: list[owners.Proc], who: dict[int, owners.Who]) -> None:
        self.facts = []  # filled only at the end: a look that failed half way says nothing
        found = self.members(self.state, procs)
        self.sizes = {c.agent: [c.bytes // MB, round(c.age_s / 3600)] for c in found}
        busy = self.jobs() if found else set()
        facts = []
        for c in found:
            sid = identity.restorable_session(c.member_dir, c.spec_sid, lambda s: transcript_of(self.home, s))  # fmt: skip
            shown, talk = (
                self.screen(c.session, c.window),
                transcript_of(self.home, sid) if sid else None,
            )
            longer, quiet = held(c, shown, procs, busy, talk, now, SLEEP_QUIET_S)
            facts.append({"agent": c.agent, "why": [code for code, _ in longer], "quiet_s": None if quiet is None else int(quiet)})  # fmt: skip
            if c.bytes < SESSION_BYTES:
                continue
            why = awake(c, shown, procs, busy, talk, now)
            what = f"would refresh {c.agent}: {c.bytes // MB} MB after {c.age_s / 86400:.0f} days, same conversation"
            self._note(now, c.agent, why, what, c.bytes - FRESH_BYTES, {"mb": c.bytes // MB, "age_h": round(c.age_s / 3600), "session": sid}, c.acts)  # fmt: skip
        used: dict[str, int] = {}
        for p in procs:
            if (w := who.get(p.pid)) and w.kind == "system" and w.owner in SERVICES:
                used[w.owner] = used.get(w.owner, 0) + p.bytes
        if big := {
            name: n for name, n in used.items() if n >= SERVICE_BYTES
        }:  # one at a time: the biggest
            name = max(big, key=big.__getitem__)
            why = ["a release is running"] if self.releasing() else []
            what = f"would restart the {name} service: {big[name] // MB} MB"
            self._note(
                now, name, why, what, big[name] - SERVICE_USUAL_BYTES, {"mb": big[name] // MB}
            )
        for p in procs:
            if p.bytes >= FSEVENTS_BYTES and os.path.basename(p.path) == "fseventsd":
                what = f"macOS file watching holds {p.bytes // (1024 * MB)} GB: only you can restart it"
                self._note(now, "fseventsd", [], what, 0, {"mb": p.bytes // MB})
        self.facts = facts

    def _note(self, now: float, subject: str, why: list[str], what: str, freed: int, facts: dict[str, Any], acts: bool = False) -> None:  # fmt: skip
        verdict = "; ".join(why) or "quiet: would refresh"
        before = self.noted.get(subject)
        if before is None or before[0] != verdict or now - before[1] >= NOTE_S:
            self.noted[subject] = (verdict, now)
            _add(self.state / LOG, {"at": _iso(now), "who": subject, "verdict": verdict, **facts})
        if why or acts:
            return
        try:
            said = json.loads((self.state / STATE).read_text())
        except (OSError, ValueError):
            said = {}
        if now - float(said.get(subject) or 0) < AGAIN_S:
            return
        _add(self.state / store.DID, {"at": _iso(now), "what": what[:80], "freed": max(0, freed), "practice": True})  # fmt: skip
        (self.state / STATE).write_text(json.dumps({**said, subject: now}))


def _add(path: Path, row: dict[str, Any]) -> None:
    with path.open("a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds")

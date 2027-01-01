"""Which claude runs in a member's pane, which session it is, and whether it runs AS its team agent (TASK-204).

Facts come from `ps` (command lines carry no token: the hub token is only ever in the process environment) and from
`<team>/members/<agent>/session.json`, the member's recorded session id. It is written by the SessionStart hook (which sees a new id
after `/clear`) and by the supervisor (from the running process's `--resume`/`--session-id`), so a restore resumes the SAME session even
for an adopted member whose id the hub never knew.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hub_teams.dialogs import MODE_FOOTERS

SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SID_ARG_RE = re.compile(r"--(?:resume|session-id)[ =]([0-9a-f-]{36})(?![\w-])")
# the flags that make up a member's launch profile besides identity and session: kept so a restore starts it the way it was running
FLAG_RES = {
    "--model": re.compile(r"--model[ =]([A-Za-z0-9._\[\]-]{1,60})(?!\S)"),
    "--effort": re.compile(r"--effort[ =]([a-z]{1,10})(?!\S)"),
    "--permission-mode": re.compile(r"--permission-mode[ =]([A-Za-z]{1,30})(?!\S)"),
}
BARE_FLAGS = ("--dangerously-skip-permissions", "--chrome", "--no-chrome")
HOOK_SLACK_S = 30.0  # a hook record this much older than the process start still belongs to it (clock rounding of `ps etime`)


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    age_s: float
    command: str


def parse_etime(s: str) -> float:
    """`[[dd-]hh:]mm:ss` -> seconds (ps etime)."""
    days, _, rest = s.rpartition("-")
    sec = 0.0
    for part in rest.split(":"):
        sec = sec * 60 + float(part)
    return sec + 86400 * float(days or 0)


def parse_ps(text: str) -> list[Proc]:
    out = []
    for line in text.splitlines():
        f = line.split(None, 3)
        if len(f) != 4:
            continue
        try:
            out.append(Proc(int(f[0]), int(f[1]), parse_etime(f[2]), f[3]))
        except ValueError:
            continue
    return out


def read_procs() -> list[Proc]:
    """Every process of this host; [] when `ps` fails (the caller then knows nothing and does nothing)."""
    try:
        r = subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,etime=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_ps(r.stdout) if r.returncode == 0 else []


def is_claude(command: str) -> bool:
    """The program (or the script an interpreter runs) is claude: its own name says so. Directory names (`~/.claude/...`) do not count."""
    for tok in command.split()[:3]:
        if tok.startswith("-"):
            continue
        name = os.path.basename(tok)
        if name == "claude" or (name.startswith("fake_claude") and name.endswith(".py")):
            return True
    return False


def claude_under(procs: list[Proc], pane_pid: int | None) -> Proc | None:
    """The claude process of a pane: the pane process itself or its nearest descendant (a restart script keeps bash on top). The nearest
    one only: claude's own children (subagent shells, `claude -p` calls) are not the member."""
    if not pane_pid:
        return None
    by_pid = {p.pid: p for p in procs}
    kids: dict[int, list[Proc]] = {}
    for p in procs:
        kids.setdefault(p.ppid, []).append(p)
    level = [by_pid[pane_pid]] if pane_pid in by_pid else []
    seen: set[int] = set()
    while level:
        for p in level:
            if is_claude(p.command):
                return p
        seen.update(p.pid for p in level)
        level = [k for p in level for k in kids.get(p.pid, []) if k.pid not in seen]
    return None


def has_children(procs: list[Proc], pid: int | None) -> bool:
    return bool(pid) and any(p.ppid == pid for p in procs)


def session_of(command: str) -> str:
    """The session id on a claude command line ("" when none). The LAST one wins: an initial prompt precedes the flags."""
    found = [s for s in SID_ARG_RE.findall(command) if SID_RE.fullmatch(s)]
    return found[-1] if found else ""


def flags_of(command: str) -> list[str]:
    """The profile flags on a claude command line (the last occurrence of each: an initial prompt precedes the flags)."""
    out: list[str] = []
    for name, rx in FLAG_RES.items():
        found = rx.findall(command)
        if found:
            out += [name, found[-1]]
    words = command.split()
    return out + [f for f in BARE_FLAGS if f in words]


def safe_flags(flags: object) -> list[str]:
    """Only known flags with well-formed values (the record is a file on disk and ends up in a shell script)."""
    words = [str(w) for w in flags] if isinstance(flags, list) else []
    return flags_of(" ".join(words))


def running_elsewhere(procs: list[Proc], sid: str) -> int | None:
    """The pid of a claude already running this session anywhere on the host (another window, a terminal): resuming it twice would
    corrupt the conversation."""
    for p in procs:
        if is_claude(p.command) and session_of(p.command) == sid:
            return p.pid
    return None


def has_identity(command: str, mcp_json: Path) -> bool:
    """The member's own mcp.json (the hub server with the member's token from the environment) is on the command line."""
    return f"--mcp-config {mcp_json}" in command or f"--mcp-config={mcp_json}" in command


def login_live(transcript: Path | None, since: float) -> bool | None:
    """Is a login error on screen LIVE? A resumed Claude Code replays old lines above a healthy prompt, so the screen alone cannot
    say: the session's LAST reply in its transcript must be an authentication failure written after `since` (its newest start).
    None = cannot tell (no transcript, no start time)."""
    if transcript is None or not since:
        return None
    try:
        with transcript.open("rb") as f:
            f.seek(max(0, transcript.stat().st_size - 256_000))
            tail = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(tail):
        try:
            o = json.loads(line)
            if o.get("type") != "assistant" or o.get("isSidechain"):
                continue
            if o.get("error") != "authentication_failed":
                return False
            at = datetime.fromisoformat(str(o["timestamp"]).replace("Z", "+00:00"))
        except (ValueError, KeyError, AttributeError):
            continue
        return at.timestamp() > since
    return False


def limit_stop(transcript: Path | None, since: float) -> str:
    """The words of Claude's own "limit reached" answer when it is the session's LAST reply, written after `since`; else "". It
    stops a team whether or not a figure said so beforehand (Claude may leave the 5-hour figure out)."""
    if transcript is None or not since:
        return ""
    try:
        with transcript.open("rb") as f:
            f.seek(max(0, transcript.stat().st_size - 256_000))
            tail = f.read().decode(errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(tail):
        try:
            o = json.loads(line)
            if o.get("type") != "assistant" or o.get("isSidechain"):
                continue
            if o.get("error") != "rate_limit":
                return ""
            at = datetime.fromisoformat(str(o["timestamp"]).replace("Z", "+00:00"))
            parts = (o.get("message") or {}).get("content") or []
            said = " ".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if at.timestamp() <= since:
            return ""
        return " ".join(said.split())[:160] or "usage limit reached"
    return ""


def failed_prompt(transcript: Path | None) -> tuple[str, str, float] | None:
    """(uuid, text, when) of the PERSON'S OWN prompt that died on an expired login with nothing done: the transcript ends with a
    human-typed user turn followed only by the authentication failure. Anything else (a hub or system turn, a turn that had
    already used tools, a later reply) is None: it is never re-sent, and no text is ever made up."""
    if transcript is None:
        return None
    try:
        with transcript.open("rb") as f:
            f.seek(max(0, transcript.stat().st_size - 1_000_000))
            tail = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    failed = False
    for line in reversed(tail):
        try:
            o = json.loads(line)
            kind = o.get("type")
            if kind not in ("user", "assistant") or o.get("isSidechain") or o.get("isMeta"):
                continue
            if kind == "assistant":
                if o.get("error") != "authentication_failed":
                    return None
                failed = True
                continue
            content = o["message"]["content"]
            if not failed or (o.get("origin") or {}).get("kind") != "human":
                return None
            if isinstance(content, list):
                if any(b.get("type") != "text" for b in content):
                    return None  # an image or a tool result cannot be typed again
                content = "\n".join(b["text"] for b in content)
            at = datetime.fromisoformat(str(o["timestamp"]).replace("Z", "+00:00"))
            return (str(o["uuid"]), str(content), at.timestamp()) if content.strip() else None
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def read_record(member_dir: Path) -> dict:
    try:
        d = json.loads((member_dir / "session.json").read_text())
        return d if isinstance(d, dict) and SID_RE.fullmatch(str(d.get("session_id"))) else {}
    except (OSError, ValueError):
        return {}


def write_record(
    member_dir: Path, session_id: str, source: str, at: float, flags: list[str] | None = None
) -> None:
    if not SID_RE.fullmatch(session_id):
        return
    member_dir.mkdir(parents=True, exist_ok=True)
    keep = safe_flags(flags if flags is not None else read_record(member_dir).get("flags"))
    tmp = member_dir / "session.json.tmp"
    row = {"session_id": session_id, "source": source, "at": at, "flags": keep}
    tmp.write_text(json.dumps(row) + "\n")
    os.replace(tmp, member_dir / "session.json")


def learn_session(member_dir: Path, proc: Proc, now: float) -> None:
    """Record the running member's session id. A hook record written since this process started is newer knowledge (`/clear` starts a
    new session under the same command line), so it is kept."""
    sid = session_of(proc.command)
    if not sid:
        return
    rec = read_record(member_dir)
    flags = flags_of(proc.command)
    if rec.get("source") == "hook" and float(rec.get("at") or 0) >= now - proc.age_s - HOOK_SLACK_S:
        if rec.get("flags") != flags:
            write_record(member_dir, rec["session_id"], "hook", float(rec["at"]), flags)
        return
    if rec.get("session_id") != sid or rec.get("source") != "process" or rec.get("flags") != flags:
        write_record(member_dir, sid, "process", now, flags)


def restorable_session(
    member_dir: Path, spec_sid: str, transcript: Callable[[str], Path | None]
) -> str:
    """The session to resume: the recorded one, else the spec's; only one that has a transcript ("" = nothing to resume, never start
    a blank session in its place)."""
    for sid in (str(read_record(member_dir).get("session_id") or ""), spec_sid):
        if sid and SID_RE.fullmatch(sid) and transcript(sid) is not None:
            return sid
    return ""


SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")
ANSI_RE = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)")


def without_dim(text: str) -> str:
    """`tmux capture-pane -e` output with every faint (SGR 2) run removed and all escapes stripped. Claude Code draws the input box's
    placeholder or suggestion faint, whatever its words are; typed text is not faint."""
    out, dim, pos = [], False, 0
    for m in SGR_RE.finditer(text):
        if not dim:
            out.append(text[pos : m.start()])
        elif "\n" in text[pos : m.start()]:
            out.append("\n" * text[pos : m.start()].count("\n"))  # keep the line structure
        pos = m.end()
        codes = [c.split(":")[0] for c in m[1].split(";")]
        i = 0
        while i < len(codes):
            c = codes[i] or "0"
            if c in ("38", "48", "58") and i + 1 < len(
                codes
            ):  # colour arguments are not attributes
                i += 3 if codes[i + 1] == "5" else 5 if codes[i + 1] == "2" else 1
                continue
            if c == "2":
                dim = True
            elif c in ("0", "22"):
                dim = False
            i += 1
    if not dim:
        out.append(text[pos:])
    return ANSI_RE.sub("", "".join(out))


def input_is_empty(pane_text: str) -> bool:
    """The input box holds nothing typed (Ayman or another sender half way through a line must not lose it). Pass the STYLED capture:
    faint placeholder text of any wording then counts as empty. No prompt visible = not known to be empty. A dialog's `❯ 1. Yes`
    counts as not empty."""
    lines = [ln.strip().strip("│").strip() for ln in without_dim(pane_text).splitlines()]
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("❯"):
            rest = lines[i][1:].strip()
            if rest and not rest.startswith('Try "'):
                return False
            for below in lines[i + 1 :]:  # typed text may start on a later line of the box
                if below.startswith("──") or any(f in below for f in MODE_FOOTERS):
                    break
                if below:
                    return False
            return True
    return False


SHELL_PROMPT_END = re.compile(r"[$%#>❯➜»]$")


def shell_line_is_empty(pane_text: str) -> bool:
    """A bare shell whose last line is a prompt with nothing after it (or a pane with nothing on it). Anything typed, or output with
    no prompt under it, is not empty."""
    lines = [ln.rstrip() for ln in without_dim(pane_text).splitlines() if ln.strip()]
    return not lines or bool(SHELL_PROMPT_END.search(lines[-1]))

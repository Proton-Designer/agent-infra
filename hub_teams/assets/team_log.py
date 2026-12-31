#!/usr/bin/env python3
"""QUIET-CONSOLE: a member's own log of updates and to-dos, so that nothing needs to be narrated in the terminal. Standard library only.

    team-log "what happened"            one update
    team-log todo "what is left"        a to-do; prints its number
    team-log close <number>             that to-do is done
    team-log show [<agent id>|all] [--hours N]
                                        open to-dos, then the updates of the last N hours (default 12), yours or a member's

One file per member, `.agent-team/LOG-<agent id>.md`: append only, plain lines, readable by the whole team, still there after a restart
or a compaction. Nothing is sent anywhere."""

from __future__ import annotations

import fcntl
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

MAX_TEXT = 500
MAX_SHOWN = 60  # updates per member; the file keeps them all
HOURS = 12.0
AGENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
LINE = re.compile(r"- (\d{4}-\d\d-\d\dT\d\d:\d\d[+-]\d{4}) (note|todo #(\d+)|closed #(\d+)): (.*)")


class Refused(Exception):
    """What was asked cannot be done; the text says why."""


def log_path(team_dir: Path, agent: str) -> Path:
    if not AGENT.fullmatch(agent):
        raise Refused(f"not an agent id: {agent!r}")
    return team_dir / f"LOG-{agent}.md"


def rows(text: str) -> list[tuple[datetime, str, int | None, str]]:
    """(time, note|todo|closed, to-do number, text) per line; a line that is not ours is skipped."""
    out: list[tuple[datetime, str, int | None, str]] = []
    for line in text.splitlines():
        m = LINE.fullmatch(line)
        if not m:
            continue
        try:
            at = datetime.strptime(m[1], "%Y-%m-%dT%H:%M%z")
        except ValueError:
            continue
        number = m[3] or m[4]
        out.append((at, m[2].split(" ")[0], int(number) if number else None, m[5]))
    return out


def open_todos(found: list[tuple[datetime, str, int | None, str]]) -> dict[int, str]:
    todos: dict[int, str] = {}
    for _, kind, number, text in found:
        if number is None:
            continue
        if kind == "todo":
            todos[number] = text
        else:
            todos.pop(number, None)
    return todos


def write(team_dir: Path, agent: str, kind: str, text: str, now: datetime) -> int | None:
    """Append one line. Returns the number of the to-do it opened or closed."""
    path = log_path(team_dir, agent)
    text = " ".join(text.split())
    if kind != "closed" and not text:
        raise Refused("nothing to write")
    if len(text) > MAX_TEXT:
        text = text[: MAX_TEXT - 3] + "..."
    with open(path, "a+", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        old = f.read()
        found = rows(old)
        number: int | None = None
        label = kind
        if kind == "todo":
            number = max((n for _, k, n, _ in found if k == "todo" and n), default=0) + 1
            label = f"todo #{number}"
        elif kind == "closed":
            number = int(text) if text.isdecimal() else 0
            todos = open_todos(found)
            if number not in todos:
                raise Refused(
                    f"no open to-do {text!r}; open: {', '.join(map(str, todos)) or 'none'}"
                )
            label, text = f"closed #{number}", todos[number]
        head = "" if old else f"# LOG: {agent}\n(Written with team-log. Append only.)\n\n"
        gap = "\n" if old and not old.endswith("\n") else ""
        f.write(f"{head}{gap}- {now:%Y-%m-%dT%H:%M%z} {label}: {text}\n")
    return number


def render(team_dir: Path, agent: str, hours: float, now: datetime) -> str:
    try:
        found = rows(log_path(team_dir, agent).read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return f"## {agent}\n(no log yet)"
    except OSError as e:
        return f"## {agent}\n(log unreadable: {type(e).__name__})"
    out = [f"## {agent}"]
    if todos := open_todos(found):
        out += ["Open:"] + [f"- #{n} {text}" for n, text in todos.items()]
    recent = [r for r in found if r[1] != "todo" and r[0] >= now - timedelta(hours=hours)]
    if not recent:
        last = f"; last update {found[-1][0]:%d %b %H:%M}" if found else ""
        return "\n".join([*out, f"(no updates in the last {hours:g} h{last})"])
    out.append(f"Last {hours:g} h:")
    if len(recent) > MAX_SHOWN:
        out.append(f"({len(recent) - MAX_SHOWN} earlier ones not shown)")
    for at, kind, number, text in recent[-MAX_SHOWN:]:
        done = f"done #{number}: " if kind == "closed" else ""
        out.append(f"- {at:%d %b %H:%M} {done}{text}")
    return "\n".join(out)


def everyone(team_dir: Path) -> list[str]:
    """The current members (they have a ROLE file), and anyone else who has a log."""
    names = {p.name[5:-3] for p in team_dir.glob("ROLE-*.md") if not p.name.endswith(".removed.md")}
    names |= {p.name[4:-3] for p in team_dir.glob("LOG-*.md")}
    return sorted(n for n in names if AGENT.fullmatch(n))


def run(args: list[str], team_dir: Path, me: str, now: datetime) -> str:
    if args[0] == "show":
        rest, hours = args[1:], HOURS
        if "--hours" in rest:
            i = rest.index("--hours")
            try:
                hours = float(rest[i + 1])
                _ = now - timedelta(hours=hours)  # too large or not a number: said below
            except (IndexError, ValueError, OverflowError):
                raise Refused("--hours needs a number of hours") from None
            if not hours > 0:
                raise Refused("--hours needs a number above 0")
            del rest[i : i + 2]
        if len(rest) > 1:
            raise Refused("show takes one agent id, or all")
        who = rest[0] if rest else me
        names = everyone(team_dir) if who == "all" else [who]
        return "\n\n".join(render(team_dir, n, hours, now) for n in names) or "(no members here)"
    if args[0] == "todo":
        return f"to-do #{write(team_dir, me, 'todo', ' '.join(args[1:]), now)}"
    if args[0] == "close":
        return f"closed #{write(team_dir, me, 'closed', ' '.join(args[1:]).lstrip('#'), now)}"
    write(team_dir, me, "note", " ".join(args), now)
    return ""


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0 if argv else 2
    folder, me = os.environ.get("AGENT_TEAM_DIR", ""), os.environ.get("AGENT_TEAM_AGENT", "")
    team_dir = Path(folder).expanduser()
    if not folder or not team_dir.is_dir():
        print("team-log: AGENT_TEAM_DIR is not a team folder", file=sys.stderr)
        return 2
    try:
        said = run(argv, team_dir, me, datetime.now().astimezone())
    except (Refused, OSError) as e:
        print(f"team-log: {e}", file=sys.stderr)
        return 1
    if said:
        print(said)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

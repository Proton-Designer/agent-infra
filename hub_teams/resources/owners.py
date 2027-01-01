"""Who holds what: every process with its memory footprint, and its owner with HOW that was found. Read once a minute.

First match wins:
  1. a deliberate daemon named by its own executable (Docker, Ollama, Neo4j, Jarvis): a member who once started it does not own it;
  2. a recorded process: a launchd service's pid, a running `agent-job` (pid + start time);
  3. the member's AGENT_TEAM_AGENT tag, or a process group the supervisor's guard saw below a member (guard.py: the same proof);
  4. the same proof on a parent;
  5. a working folder inside a team's home folder;
  6. an app bundle, its own or a parent's, or the app macOS holds responsible for it;
  7. an Apple path: "macOS".
Else "unknown", which is listed and never acted on. The environment holds the hub token: only `guard.read_tags` reads it, and
it keeps the tag alone."""

from __future__ import annotations

import ctypes
import functools
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hub_teams import guard, host_metrics, identity, jobs

Run = Callable[[list[str]], str]
APPLE = ("/System/", "/usr/libexec/", "/usr/sbin/", "/usr/bin/", "/sbin/", "/bin/", "/Library/Apple/", "/Library/Developer/")  # fmt: skip
SERVICE_LABELS = ("com.agent-infra.", "homebrew.mxcl.", "sh.brew.")
DAEMONS = {"Docker VM": "Docker", "Docker": "Docker", "colima": "Docker", "limactl": "Docker", "ollama": "Ollama",
           "Neo4j": "neo4j", "Jarvis listener": "jarvis", "whisper-server": "jarvis", "tailscaled": "tailscaled"}  # fmt: skip
BUSY_SHARE = 0.02  # of one core over the gap between two looks: above this an owner is not idle
ORPHAN_AGE_S = 600.0
SHOWN = 12  # rows at most: the biggest owners, and the rest summed as "others"
MAX_LEFTOVERS = 10


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    age_s: float
    cpu_s: float
    command: str  # matched only; never written anywhere
    exe: str
    bytes: int

    @property
    def path(self) -> str:
        """For matching only: a command line can hold a secret, so no word of it is ever written."""
        return self.exe or self.command.split(" -", 1)[0]

    @property
    def name(self) -> str:
        """From the executable the kernel runs, never from the command line (which only picks a fixed label)."""
        return (
            host_metrics.process_name(self.exe, self.command)[0] if self.exe else "unknown program"
        )


@dataclass(frozen=True)
class Who:
    owner: str
    kind: str  # agent | team | app | system | unknown
    found_by: str


UNKNOWN = Who("unknown", "unknown", "nothing")


def parse_table(
    text: str,
    exe: Callable[[int], str] = host_metrics.exe_of,
    footprint: Callable[[int], int | None] = host_metrics.footprint_of,
) -> list[Proc]:
    """`ps -axww -o pid=,ppid=,pgid=,etime=,time=,rss=,command=`."""
    out = []
    for line in text.splitlines():
        f = line.split(None, 6)
        if len(f) != 7:
            continue
        try:
            pid, ppid, pgid, rss = int(f[0]), int(f[1]), int(f[2]), int(f[5]) * 1024
            age, cpu = identity.parse_etime(f[3]), identity.parse_etime(f[4])
        except ValueError:
            continue
        out.append(Proc(pid, ppid, pgid, age, cpu, f[6], exe(pid), footprint(pid) or rss))
    return out


def read_table(run: Run = host_metrics._run) -> list[Proc]:
    return parse_table(run(["/bin/ps", "-axww", "-o", "pid=,ppid=,pgid=,etime=,time=,rss=,command="]))  # fmt: skip


@functools.lru_cache(maxsize=1)
def _lib(path: str) -> ctypes.CDLL:
    return ctypes.CDLL(path)


def cwd_of(pid: int) -> str:
    """The working folder of one of this user's processes ("" when it will not say)."""
    size = 2352  # struct proc_vnodepathinfo; the current folder's path starts at 152
    buf = ctypes.create_string_buffer(size)
    try:
        n = _lib("/usr/lib/libproc.dylib").proc_pidinfo(pid, 9, ctypes.c_uint64(0), buf, size)
    except (OSError, AttributeError):
        return ""
    return buf.raw[152:1176].split(b"\0", 1)[0].decode("utf-8", "replace") if n == size else ""


def responsible_for(pid: int) -> int:
    """The process macOS holds responsible for this one (an app, for its helper services); the pid itself when it will not say."""
    try:
        got = _lib("/usr/lib/libSystem.B.dylib").responsibility_get_pid_responsible_for_pid(pid)
    except (OSError, AttributeError):
        return pid
    return got if got > 0 else pid


def launchd_records(listing: str) -> dict[int, Who]:
    """`launchctl list` -> the pid of each service that is not Apple's or a plain app."""
    out = {}
    for line in listing.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        label = parts[2].strip()
        if label.startswith(("com.apple.", "application.")):
            continue
        if label.startswith("com.jarvis."):
            who = Who("jarvis", "system", "launchd")
        elif ours := next((p for p in SERVICE_LABELS if label.startswith(p)), ""):
            who = Who(label[len(ours) :][:40], "system", "launchd")
        else:
            who = Who(label[:40], "app", "launchd")
        out[int(parts[0])] = who
    return out


def job_records(
    folder: Path,
    agents: set[str],
    started: Callable[[int], float | None],
) -> dict[int, Who]:
    """Running `agent-job` holders of a team member: the recorded pid, if it is still the process that wrote the record."""
    out = {}
    for f in folder.glob("*.holder"):
        try:
            d = json.loads(f.read_text())
            pid, who, since = int(d["pid"]), str(d["who"]), float(d["since"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        at = started(pid)
        if who in agents and at is not None and at <= since + 5:
            out[pid] = Who(who, "agent", "agent-job")
    return out


def team_facts(state: Path) -> tuple[set[str], dict[str, str]]:
    """(the member agent ids, {team home folder: team}) from the supervisor's registry files."""
    agents: set[str] = set()
    homes: dict[str, str] = {}
    for f in sorted((state / "teams").glob("*.json")):
        try:
            spec = json.loads(f.read_text())["spec"]
            agents |= {str(m["agent_id"]) for m in spec.get("members") or []}
            home = str(spec.get("home_dir") or "").rstrip("/")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        if home and Path(home) != Path.home():
            homes[home] = f.stem
    return agents, homes


@dataclass
class Facts:
    records: dict[int, Who] = field(default_factory=dict)
    tags: dict[int, str] = field(default_factory=dict)
    groups: guard.Groups = field(default_factory=guard.Groups)
    homes: dict[str, str] = field(default_factory=dict)
    cwd: Callable[[int], str] = cwd_of
    responsible: Callable[[int], int] = responsible_for


def _daemon(p: Proc) -> Who | None:
    name = DAEMONS.get(p.name) or DAEMONS.get(os.path.basename(p.path))
    return Who(name, "system", "program") if name else None


def _proof(p: Proc, facts: Facts, now: float) -> Who | None:
    """What is on record about this very process."""
    if who := facts.records.get(p.pid):
        return who
    if agent := facts.tags.get(p.pid):
        return Who(agent, "agent", "tag")
    if agent := facts.groups.owner(p.pgid, now - p.age_s):
        return Who(agent, "agent", "group")
    return None


def _bundle(p: Proc) -> Who | None:
    m = re.search(
        r"/([^/]+)\.app/Contents/", p.exe
    )  # its name is written down: from the executable only
    if not m or p.exe.startswith(APPLE) or m[1] == "Python":  # Python.app is any script
        return None
    return Who(m[1][:40], "app", "app")


def _parents(p: Proc, by_pid: dict[int, Proc]) -> list[Proc]:
    out, seen = [], {p.pid}
    while p.ppid > 1 and p.ppid not in seen and (up := by_pid.get(p.ppid)):
        seen.add(up.pid)
        out.append(up)
        p = up
    return out


def _root(p: Proc, by_pid: dict[int, Proc], facts: Facts) -> Proc:
    """A helper belongs to its app: climb while the parent is the same app (a member's own tag stops the climb)."""
    mine = _bundle(p)
    while mine and p.ppid > 1 and (up := by_pid.get(p.ppid)) and _bundle(up) == mine:
        if facts.tags.get(p.pid) not in (None, facts.tags.get(up.pid)):
            break
        p = up
    return p


def _find(p: Proc, by_pid: dict[int, Proc], facts: Facts, now: float) -> Who:
    if who := _daemon(p) or facts.records.get(p.pid):
        return who
    # an app macOS itself started is that app, whoever asked for it (`open`); a browser with a profile of its own is somebody's
    if p.ppid == 1 and (who := _bundle(p)) and not own_profile(p):
        return who
    if who := _proof(p, facts, now):
        return who
    parents = _parents(p, by_pid)
    for up in parents:
        if who := _daemon(up) or _proof(up, facts, now):
            return Who(who.owner, who.kind, "parent")
    folder = facts.cwd(p.pid)
    for home, team in sorted(facts.homes.items(), key=lambda kv: -len(kv[0])):
        if folder == home or folder.startswith(home + "/"):
            return Who(team, "team", "folder")
    if host_metrics.process_name(p.path, p.command)[1]:
        return Who("Claude Code outside a team", "app", "program")
    if who := _bundle(p):
        return who
    for up in parents:
        if who := _bundle(up):
            return Who(who.owner, who.kind, "parent")
    r = facts.responsible(p.pid)
    if r != p.pid and (boss := by_pid.get(r)):
        if who := _daemon(boss) or _proof(boss, facts, now) or _bundle(boss):
            return Who(who.owner, who.kind, "responsible")
    if p.path.startswith(APPLE):
        return Who("macOS", "system", "path")
    return UNKNOWN


def resolve(procs: list[Proc], facts: Facts, now: float) -> dict[int, Who]:
    by_pid = {p.pid: p for p in procs}
    return {p.pid: _find(_root(p, by_pid, facts), by_pid, facts, now) for p in procs}


class Idle:
    """Since when each owner's processes have used next to no CPU. None until two looks exist; a lower bound at first."""

    def __init__(self) -> None:
        self.cpu: dict[int, float] = {}
        self.busy: dict[str, float] = {}
        self.at: float | None = None

    def update(self, now: float, procs: list[Proc], who: dict[int, Who]) -> dict[str, int]:
        used: dict[str, float] = {}
        gap = now - self.at if self.at is not None else 0.0
        for p in procs:
            before = self.cpu.get(p.pid, 0.0 if p.age_s <= gap else p.cpu_s)
            owner = who[p.pid].owner
            used[owner] = used.get(owner, 0.0) + max(0.0, p.cpu_s - before)
        first = self.at is None
        self.cpu, self.at = {p.pid: p.cpu_s for p in procs}, now
        out = {}
        for owner, cpu in used.items():
            if owner not in self.busy or cpu > BUSY_SHARE * gap:
                self.busy[owner] = now
            if not first:
                out[owner] = int(now - self.busy[owner])
        self.busy = {o: t for o, t in self.busy.items() if o in used}
        return out


def table(procs: list[Proc], who: dict[int, Who], idle: dict[str, int]) -> list[dict[str, Any]]:
    """One row per owner, biggest first; past SHOWN rows the smaller ones are one "others" row."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    proofs: dict[tuple[str, str], dict[str, int]] = {}
    for p in procs:
        w = who[p.pid]
        key = (w.owner, w.kind)
        row = rows.setdefault(key, {"owner": w.owner, "kind": w.kind, "bytes": 0, "procs": 0, "idle_s": idle.get(w.owner), "found_by": ""})  # fmt: skip
        row["bytes"] += p.bytes
        row["procs"] += 1
        proofs.setdefault(key, {})[w.found_by] = proofs.get(key, {}).get(w.found_by, 0) + p.bytes
    for key, row in rows.items():
        row["found_by"] = max(proofs[key], key=proofs[key].__getitem__)
    ranked = sorted(rows.values(), key=lambda r: -r["bytes"])
    if len(ranked) <= SHOWN:
        return ranked
    unknown = [r for r in ranked if r["kind"] == "unknown"]  # always listed by itself
    keep = [r for r in ranked if r not in unknown][: SHOWN - 1 - len(unknown)] + unknown
    rest = [r for r in ranked if r not in keep]
    others = {"owner": "others", "kind": "other", "bytes": sum(r["bytes"] for r in rest), "procs": sum(r["procs"] for r in rest),
              "idle_s": None, "found_by": "sum"}  # fmt: skip
    return [*sorted(keep, key=lambda r: -r["bytes"]), others]


def own_profile(p: Proc) -> str:
    """The profile folder a browser's main process was given, "" for anything else. Ayman's own browser is given none."""
    if " --type=" in p.command or os.path.basename(p.path).lower() not in guard.BROWSERS:
        return ""
    m = guard.PROFILE_RE.search(p.command)
    profile = os.path.normpath(m.group(1).strip().strip("'\"")) if m else ""
    return "" if "/Library/" in profile or ".." in profile.split(os.sep) else profile


def leftovers(
    procs: list[Proc], who: dict[int, Who], records: dict[int, Who], now: float
) -> list[dict[str, Any]]:
    """Orphans (their starter is gone) that look forgotten: browsers with a profile of their own, and programs provably a
    member's. An app is never one of the second kind. `would` is what a later step would do; nothing is done here. Only a
    headless browser on a temporary profile, or a plain program a member's own command left behind, would ever be closed."""
    theirs = [guard.Proc(p.pid, p.ppid, p.pgid, p.age_s, p.command) for p in procs]
    spared = guard.sanctioned(theirs, guard.DEFAULT_KEEP)
    by_pid = {p.pid: p for p in procs}
    out = []
    for p, g in zip(procs, theirs, strict=True):
        if p.ppid != 1 or p.age_s < ORPHAN_AGE_S or p.pid in spared or p.pid in records:
            continue
        w = who[p.pid]
        tree = {q.pid for q in guard.descendants(theirs, [p.pid])}
        if profile := own_profile(p):
            headless = guard.headless_browser(g)
            port = headless.port if headless else 0
            unused = headless is not None and p.age_s >= guard.HEADLESS_IDLE_S and not guard.named_by_outsider(theirs, tree, port, profile, os.getpid())  # fmt: skip
            what = (
                "headless test browser"
                if headless
                else "browser with a test profile, with a window"
            )
            would = "close" if unused else "list"
            why = "its starter is gone and no program names it" if unused else "its starter is gone"
        elif (
            w.kind == "agent"
            and w.found_by in ("tag", "group")
            and not guard.kept(p.command)
            and not _bundle(p)
        ):
            what = f"program left running ({p.name})"
            would, why = "close", "the command that started it has ended"
        else:
            continue
        born = jobs.proc_info(
            p.pid
        )  # the kernel's start time: the id stays the same from look to look
        out.append({"id": f"{p.pid}+{int(born[0] if born else now - p.age_s)}", "what": what,
                    "owner": w.owner if w.kind in ("agent", "team") else "unknown",
                    "bytes": sum(by_pid[x].bytes for x in tree if x in by_pid), "age_s": int(p.age_s), "would": would, "why": why})  # fmt: skip
    return sorted(out, key=lambda r: -r["bytes"])[:MAX_LEFTOVERS]

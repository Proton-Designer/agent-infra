"""RUNAWAY-GUARD A: nothing a team member started may outlive the command that started it.

Background children of an agent's shell (`( while :; do :; done ) &`, a dev server, a test worker) are orphaned (ppid 1) when the
command ends, and nothing owned them after that: on 2026-12-02 ten such loops spun for 5.5 h and took the hub down with the machine.

Ownership must be PROVABLE, never guessed from a name or a pattern. Two facts prove it:
  * PROCESS GROUP. Every few seconds the guard walks the descendants of each member's claude (a member's claude is the process whose
    environment says AGENT_TEAM_AGENT=<agent id>: `launch.sh` exports it) and remembers their process groups with the time span they
    were seen in. A shell's background jobs stay in its group after it exits and they are orphaned, so an orphan in a remembered group
    that was STARTED inside that span is the member's. (macOS hides the environment of Apple's own binaries such as /bin/zsh and
    /bin/sleep from `ps`, which is exactly what a busy-loop subshell is: the environment alone cannot prove it.)
  * ENVIRONMENT. Where `ps -e` does show it (node, python, vitest workers: any non-Apple binary) the same tag proves it directly.
A process is reaped only when it is an orphan (ppid 1) older than a grace period, owned by one of those two proofs, and not tmux or
claude (the panes and the members are the supervisor's, not ours). Never a pkill by pattern; the hub, brain and the supervisor are
never in a member's group and carry no tag. The environment of a process holds the hub token: `ps -e` output is reduced to the tag at
once and never stored or logged.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hub_teams import budget, identity

TAG_RE = re.compile(r"(?:^|\s)AGENT_TEAM_AGENT=([A-Za-z0-9][A-Za-z0-9_.-]{0,63})(?=\s|$)")
ORPHAN_AGE_S = (
    90.0  # an orphan younger than this may be a command that is just handing a daemon over
)
KILL_AFTER_S = 10.0  # TERM first; a process still there this much later is killed
SWEEP_EVERY_S = 5.0  # the group walk: a command that lives longer than this is seen
TAGS_EVERY_S = (
    30.0  # `ps -e` (the whole environment of every process) is the costly read: not every sweep
)
SPAN_SLACK_S = 15.0  # an orphan may have been started this long after its group was last seen (a process born as the leader exited)
SPAN_GAP_S = 300.0  # a group seen again within this long is the same span (a supervisor restart), after it a reused pgid: a new span
GROUP_KEEP_S = 86400.0  # a remembered group is forgotten when nothing of it was seen this long
ORPHAN_CPU = 0.3  # cores: an orphan is reaped only while it keeps burning CPU (the incident); a quiet one is reported, not killed
HOT_FOR_S = 60.0  # ... for this long
AGENT_JOB_RE = re.compile(r"(?:^|[\s/'\"(;])agent-job(?:\s|$)")
# deliberate daemons that this host's own services need and that a member's shell may have started (the Docker/Neo4j VM, ollama): found live
# by the first sweep on the Mini (colima's limactl, tagged to the lead, 6 days old). Never reaped, however busy. Add more with HUB_GUARD_KEEP.
DEFAULT_KEEP = ("limactl", "colima", "com.docker", "dockerd", "ollama", "neo4j", "qemu")
HEADLESS_AGE_S = 600.0  # HEADLESS-ORPHAN: an orphaned headless browser is reaped after this long
BROWSERS = ("microsoft edge", "msedge", "google chrome", "chromium", "chrome", "google chrome for testing", "headless_shell", "chrome-headless-shell")  # fmt: skip
HEADLESS_IDLE_S = 10800.0  # ... and only after it has shown no sign of use for this long, continuously (see sweep_headless)
# An idle headless Edge is never silent and never steady: measured on this Mini, its tree bursts every 1-2 minutes (1-11 CPU s in one
# 5 s sweep, 8 -> 31 processes) and adds 0.2-0.5 CPU s per sweep in between (~9% of a core, 14+ minutes after the start). So NO single sweep
# says "in use" (a spike rule would keep an unused browser alive for ever). Use shows in three other ways: a client attached, a script that
# names its port or profile, and a higher AVERAGE: over the whole window the tree must stay under HEADLESS_MEAN_CORES (a busier browser
# is not idle; its window restarts).
HEADLESS_MEAN_CORES = 0.15
TEMP_ROOTS = ("/private/tmp/", "/tmp/", "/private/var/folders/", "/var/folders/")
HEADLESS_RE = re.compile(r"(?:^|\s)--headless(?:=\S*)?(?=\s|$)")
PROFILE_RE = re.compile(r"--user-data-dir=(.*?)(?=\s--|$)")
PORT_RE = re.compile(r"--remote-debugging-port=(\d+)")
KEEP = ("tmux", "claude")  # programs that are never reaped, tagged or not


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    age_s: float
    command: str


def read_procs() -> list[Proc]:
    """Every process of this host with its process group; [] when `ps` fails (then nothing is known and nothing is done)."""
    try:
        r = subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,pgid=,etime=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        f = line.split(None, 4)
        if len(f) != 5:
            continue
        try:
            out.append(Proc(int(f[0]), int(f[1]), int(f[2]), identity.parse_etime(f[3]), f[4]))
        except ValueError:
            continue
    return out


def proc_tags(proc: Path = Path("/proc")) -> dict[int, str]:
    """`read_tags` from Linux's /proc. An environment that cannot be read (another user's process, or one that is gone) is nobody's.
    Only the tag is kept: the environment holds the hub token."""
    tags: dict[int, str] = {}
    try:
        entries = list(proc.iterdir())
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            items = (entry / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        for item in items:
            name, _, value = item.partition(b"=")
            if name != b"AGENT_TEAM_AGENT":
                continue
            m = TAG_RE.search("AGENT_TEAM_AGENT=" + value.decode("ascii", "replace"))
            if m and m.group(1).encode() == value:
                tags[int(entry.name)] = m.group(1)
            break
    return tags


def read_tags(platform: str = sys.platform, proc: Path = Path("/proc")) -> dict[int, str]:
    """pid -> the member agent id in that process's environment (only processes whose environment `ps` shows AND carries the tag).
    {} when `ps` fails. Each line is reduced to the tag at once: the environment holds the hub token. Linux's `ps` has no `-E`."""
    if platform != "darwin":
        return proc_tags(proc)
    try:
        r = subprocess.run(
            ["ps", "-axwwE", "-o", "pid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        return {}
    tags: dict[int, str] = {}
    for line in r.stdout.splitlines():
        pid, _, rest = line.strip().partition(" ")
        if not pid.isdigit():
            continue
        m = TAG_RE.search(rest)
        if m:
            tags[int(pid)] = m.group(1)
    return tags


def kept(command: str) -> bool:
    if identity.is_claude(command):
        return True
    toks = command.split()
    return bool(toks) and os.path.basename(toks[0].lstrip("-")) in KEEP


def descendants(procs: list[Proc], roots: list[int]) -> list[Proc]:
    """The roots and everything below them."""
    kids: dict[int, list[Proc]] = {}
    for p in procs:
        kids.setdefault(p.ppid, []).append(p)
    by_pid = {p.pid: p for p in procs}
    out, seen, level = [], set(roots), [r for r in roots if r in by_pid]
    while level:
        nxt = []
        for pid in level:
            out.append(by_pid[pid])
            for k in kids.get(pid, []):
                if k.pid not in seen:
                    seen.add(k.pid)
                    nxt.append(k.pid)
        level = nxt
    return out


@dataclass(frozen=True)
class Orphan:
    pid: int
    agent: str
    team: str
    age_s: float
    command: str
    proof: str  # "group" | "env"


class Groups:
    """The process groups of the members' descendants: pgid -> {agent, first, last} (the span of time it was seen alive), kept in a file
    so a supervisor restart does not forget a group whose leader is already gone."""

    def __init__(self, path: Path | None = None):
        self.path, self.g = path, {}
        if path:
            try:
                raw = json.loads(path.read_text())
                self.g = {
                    int(k): {
                        "agent": str(v["agent"]),
                        "first": float(v["first"]),
                        "last": float(v["last"]),
                    }
                    for k, v in raw.items()
                }
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self.g = {}

    def see(self, pgid: int, agent: str, now: float) -> None:
        cur = self.g.get(pgid)
        if cur and cur["agent"] == agent and now - cur["last"] <= SPAN_GAP_S:
            cur["last"] = now
        else:  # new, or the pgid was reused by another member's / a later group: a new span
            self.g[pgid] = {"agent": agent, "first": now, "last": now}

    def owner(self, pgid: int, started: float) -> str | None:
        cur = self.g.get(pgid)
        if cur and cur["first"] - SPAN_SLACK_S <= started <= cur["last"] + SPAN_SLACK_S:
            return cur["agent"]
        return None

    def forget(self, now: float) -> None:
        for k in [k for k, v in self.g.items() if now - v["last"] > GROUP_KEEP_S]:
            del self.g[k]

    def save(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({str(k): v for k, v in self.g.items()}))
        os.replace(tmp, self.path)


def find_orphans(
    procs: list[Proc],
    tags: dict[int, str],
    owners: dict[str, str],
    groups: Groups,
    now: float,
    min_age_s: float | None = None,
    me: int | None = None,
) -> list[Orphan]:
    """Orphaned processes that provably belong to a member (`owners`: agent id -> team slug of this host's teams)."""
    me = os.getpid() if me is None else me
    min_age = ORPHAN_AGE_S if min_age_s is None else min_age_s
    out = []
    for p in procs:
        if p.ppid != 1 or p.pid == me or p.age_s < min_age or kept(p.command):
            continue
        agent, proof = tags.get(p.pid), "env"
        if agent not in owners:
            agent, proof = groups.owner(p.pgid, now - p.age_s), "group"
        if agent in owners:
            out.append(Orphan(p.pid, agent, owners[agent], p.age_s, p.command, proof))
    return out


def sanctioned(procs: list[Proc], keep: tuple[str, ...] = ()) -> set[int]:
    """Processes that must never be reaped: anything of an `agent-job` run (the sanctioned way to run a long job: its whole tree, the
    shell that started it, its process group) and whatever matches HUB_GUARD_KEEP (comma-separated command substrings)."""
    by_pid = {p.pid: p for p in procs}
    seeds = {
        p.pid
        for p in procs
        if AGENT_JOB_RE.search(p.command) or any(k and k in p.command for k in keep)
    }
    out = set(seeds) | {p.pid for p in descendants(procs, list(seeds))}
    groups = {by_pid[pid].pgid for pid in seeds}
    out |= {p.pid for p in procs if p.pgid in groups}
    for pid in seeds:  # and the chain of parents above it
        ppid = by_pid[pid].ppid
        seen: set[int] = set()
        while ppid in by_pid and ppid != 1 and ppid not in seen:
            seen.add(ppid)
            out.add(ppid)
            ppid = by_pid[ppid].ppid
    return out


@dataclass(frozen=True)
class Headless:
    pid: int
    port: int  # 0: none (a pipe or no debugging at all)
    profile: str
    age_s: float
    command: str


def headless_browser(p: Proc) -> Headless | None:
    """The main process of a headless Chromium-family browser whose profile is in a temp/scratch folder, else None. A browser
    without --headless, a helper (--type=...), and any profile outside a temp folder (Ayman's own) are never matched."""
    cmd = p.command
    exe = cmd.split(" --", 1)[0].strip()
    if (
        " --type=" in cmd
        or "helper" in exe.lower()
        or os.path.basename(exe).lower() not in BROWSERS
    ):
        return None
    if not HEADLESS_RE.search(cmd):
        return None
    m = PROFILE_RE.search(cmd)
    profile = os.path.normpath(m.group(1).strip().strip("'\"")) if m else ""
    if not profile or "/Library/" in profile or ".." in profile.split(os.sep):
        return None
    in_temp = profile.startswith(TEMP_ROOTS) or "/scratchpad/" in profile + "/"
    tmpdir = os.environ.get("TMPDIR", "").rstrip("/")
    if not (in_temp or (tmpdir and profile.startswith(tmpdir + "/"))):
        return None
    port = PORT_RE.search(cmd)
    return Headless(p.pid, int(port.group(1)) if port else 0, profile, p.age_s, cmd)


def read_cputime() -> dict[int, float]:
    """pid -> cumulative CPU seconds (`ps` TIME, [dd-][hh:]mm:ss.ss); {} when ps fails (then nothing is known and nothing is reaped)."""
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,time="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out: dict[int, float] = {}
    if r.returncode != 0:
        return out
    for line in r.stdout.splitlines():
        f = line.split()
        if len(f) != 2 or not f[0].isdigit():
            continue
        days, _, clock = f[1].rpartition("-")
        try:
            secs = 0.0
            for part in clock.split(":"):
                secs = secs * 60 + float(part)
            out[int(f[0])] = int(days or 0) * 86400 + secs
        except ValueError:
            continue
    return out


def named_by_outsider(procs: list[Proc], tree: set[int], port: int, profile: str, me: int) -> bool:
    """Does any process outside the browser's own tree name its debugging port or its profile folder on its command line? A test
    script that drives a detached browser with light commands (/json, evaluate, a screenshot: 0.2-0.4 CPU s, a connection that is
    rarely open at a sample) is such a process: while it runs the browser is in use. Errs towards "in use"."""
    port_re = re.compile(rf"(?<![\w.]){port}(?!\w)") if port else None
    for q in procs:
        if q.pid in tree or q.pid == me:
            continue
        if profile in q.command or (port_re and port_re.search(q.command)):
            return True
    return False


def lsof_path(platform: str = sys.platform) -> str:
    if platform == "darwin":
        return "/usr/sbin/lsof"
    return shutil.which("lsof") or "/usr/bin/lsof"


def client_pids(port: int) -> set[int] | None:
    """Pids with an ESTABLISHED connection to this local port (both ends show up: the browser's and its client's); None when lsof
    fails, which means "cannot tell" and nothing is reaped."""
    try:
        r = subprocess.run(
            [lsof_path(), "-nP", f"-iTCP:{port}", "-sTCP:ESTABLISHED", "-Fp"],
            capture_output=True, text=True, errors="replace", timeout=20,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode not in (0, 1):
        return None
    return {
        int(line[1:]) for line in r.stdout.splitlines() if line[:1] == "p" and line[1:].isdigit()
    }


class Reaper:
    """One sweep = learn the members' groups, find the orphans, TERM the new ones, KILL those that ignored it. The KILL is by pid after the
    same pid was found again with the same command (a reused pid is a different process and is left alone)."""

    def __init__(
        self,
        procs: Callable[[], list[Proc]] = read_procs,
        tags: Callable[[], dict[int, str]] = read_tags,
        kill: Callable[[int, int], None] = os.kill,
        log: Callable[..., None] | None = None,
        state: Path | None = None,
        cpu: Callable[[], dict[int, float]] = budget.read_cpu,
        keep: tuple[str, ...] | None = None,
    ):
        self.procs, self.tags, self.kill, self._log = procs, tags, kill, log
        self.groups = Groups(state)
        self.cpu = cpu
        self.keep = DEFAULT_KEEP + (
            tuple(k for k in os.environ.get("HUB_GUARD_KEEP", "").split(",") if k)
            if keep is None
            else keep
        )
        self._hot: dict[
            int, tuple[str, float]
        ] = {}  # pid -> (command, since when it has been burning CPU)
        self._seen: set[int] = set()
        self._termed: dict[int, tuple[str, float]] = {}  # pid -> (command, when TERM was sent)
        self._tags: dict[int, str] = {}
        self._tags_at = -1e9
        self._no_env: set[int] = set()
        self._below: dict[
            int, str
        ] = {}  # pid -> agent, everything below a member's claude at the last sweep
        self.clients: Callable[[int], set[int] | None] = client_pids
        self.cputime: Callable[[], dict[int, float]] = read_cputime
        # pid -> (start time, idle since, each tree pid's CPU at the last sweep, CPU the tree spent since "idle since")
        self._hl_idle: dict[int, tuple[float, float, dict[int, float], float]] = {}
        self._hl_termed: dict[int, tuple[str, float]] = {}

    def log(self, event: str, **kw: object) -> None:
        if self._log:
            self._log(event, **kw)

    def _read_tags(self, procs: list[Proc], now: float) -> dict[int, str]:
        claude = {p.pid for p in procs if identity.is_claude(p.command)}
        if now - self._tags_at >= TAGS_EVERY_S or not claude <= self._tags.keys() | self._no_env:
            self._tags, self._tags_at = self.tags(), now
            self._no_env = {
                pid for pid in claude if pid not in self._tags
            }  # a claude whose env is hidden is not asked again each sweep
        return self._tags

    def learn(
        self, procs: list[Proc], tags: dict[int, str], owners: dict[str, str], now: float
    ) -> None:
        """Remember the process group of everything that descends from a member's claude (and of anything else that carries the tag)."""
        roots: dict[int, str] = {
            p.pid: tags[p.pid]
            for p in procs
            if identity.is_claude(p.command) and tags.get(p.pid) in owners
        }
        self._below = {}
        for pid, agent in roots.items():
            for p in descendants(procs, [pid]):
                self.groups.see(p.pgid, agent, now)
                self._below[p.pid] = agent
        for p in procs:
            if tags.get(p.pid) in owners and p.ppid != 1:
                self.groups.see(p.pgid, tags[p.pid], now)

    def owned(self, procs: list[Proc], owners: dict[str, str], now: float) -> dict[int, str]:
        """pid -> member agent id for every LIVE process that provably belongs to a member (below its claude, in a remembered group, or
        tagged). Valid after a sweep (it uses what the sweep learned)."""
        tags, out = self._tags, {}
        for p in procs:
            agent = tags.get(p.pid)
            if agent not in owners:
                agent = self.groups.owner(p.pgid, now - p.age_s)
            if agent in owners:
                out[p.pid] = agent
        for pid, agent in self._below.items():
            if agent in owners:
                out.setdefault(pid, agent)
        return out

    def sweep(
        self, owners: dict[str, str], now: float, procs: list[Proc] | None = None
    ) -> list[Orphan]:
        procs = self.procs() if procs is None else procs
        if not procs or not owners:
            self._termed.clear()  # knows nothing: does nothing
            return []
        tags = self._read_tags(procs, now)
        self.learn(procs, tags, owners, now)
        self.groups.forget(now)
        spared = sanctioned(procs, self.keep)
        cpu = self.cpu()
        found, quiet = [], []
        for o in find_orphans(procs, tags, owners, self.groups, now):
            if o.pid in spared:
                continue
            hot = self._hot.get(o.pid)
            if cpu.get(o.pid, 0.0) < ORPHAN_CPU:
                self._hot.pop(o.pid, None)  # not burning CPU: reported, never killed
                quiet.append(o)
                continue
            if hot is None or hot[0] != o.command:
                self._hot[o.pid] = hot = (o.command, now)
            if now - hot[1] >= HOT_FOR_S or self._termed.get(o.pid, ("",))[0] == o.command:
                found.append(o)
        for o in quiet:
            if o.pid not in self._seen:
                self._seen.add(o.pid)
                self.log(
                    "orphan_seen",
                    team=o.team,
                    member=o.agent,
                    pid=o.pid,
                    age_s=int(o.age_s),
                    command=o.command[:200],
                )
        self._seen &= {p.pid for p in procs}
        for pid in [k for k in self._hot if k not in {p.pid for p in procs}]:
            del self._hot[pid]
        self.groups.save()
        still = {o.pid for o in found}
        for pid in [p for p in self._termed if p not in still]:
            del self._termed[pid]  # it ended (or is no longer provably an orphan)
        done = []
        for o in found:
            sent = self._termed.get(o.pid)
            if sent and sent[0] != o.command:  # same pid, another process: start over
                del self._termed[o.pid]
                sent = None
            if sent is None:
                self._signal(o, signal.SIGTERM)
                self._termed[o.pid] = (o.command, now)
                done.append(o)
                self._said(o, "TERM")
            elif now - sent[1] >= KILL_AFTER_S:
                self._signal(o, signal.SIGKILL)
                self._said(o, "KILL")
        return done

    def sweep_headless(self, now: float, procs: list[Proc] | None = None) -> list[Headless]:
        """HEADLESS-ORPHAN: end a headless browser (temp profile) that nothing owns any more: parent is launchd, older than
        HEADLESS_AGE_S, and for a CONTINUOUS HEADLESS_IDLE_S (state kept per pid and start time, in memory) no process outside its own tree
        holds a connection to its debugging port or names its port or profile on its command line, and its whole tree averages under
        HEADLESS_MEAN_CORES over the window (single bursts do not count: an unused Edge bursts every minute or two). A client or a script naming
        it restarts the clock: a test that connects per command is never idle for long. Needs no owner proof: the conditions are the proof (a
        browser with a window, or on Ayman's profile, never matches). TERM, KILL 10 s later by pid."""
        procs = self.procs() if procs is None else procs
        if not procs:
            self._hl_termed.clear()
            return []
        found: list[Headless] = []
        cpu = self.cputime()
        seen: set[int] = set()
        for p in procs:
            h = headless_browser(p)
            if h is None or p.ppid != 1 or p.age_s < HEADLESS_AGE_S:
                continue
            seen.add(p.pid)
            sent = self._hl_termed.get(p.pid)
            if (
                sent and sent[0] == p.command
            ):  # already told to go: no idle test any more, only the KILL that follows
                found.append(h)
                continue
            tree = {q.pid for q in descendants(procs, [p.pid])}
            holders = self.clients(h.port) if h.port else set()
            if (
                holders is None
                or holders - tree
                or p.pid not in cpu
                or named_by_outsider(procs, tree, h.port, h.profile, os.getpid())
            ):
                self._hl_idle.pop(
                    p.pid, None
                )  # a client is attached, a script names it, or we cannot tell: in use
                continue
            now_cpu = {
                pid: cpu[pid] for pid in tree if pid in cpu
            }  # a helper that ended between the two reads is simply gone
            start = now - p.age_s
            state = self._hl_idle.get(p.pid)
            if (
                state is None or abs(state[0] - start) > 30.0
            ):  # first time seen, or a reused pid: the clock starts now
                state = (start, now, now_cpu, 0.0)
            else:
                known = {
                    pid: c for pid, c in state[2].items() if pid in tree
                } | now_cpu  # a missed read keeps its last value
                delta = sum(max(0.0, c - state[2].get(pid, 0.0)) for pid, c in now_cpu.items())
                spent = state[3] + delta
                if now - state[1] >= HEADLESS_IDLE_S and spent > HEADLESS_MEAN_CORES * (
                    now - state[1]
                ):
                    state = (start, now, known, 0.0)  # busy on average: not idle, a new window
                else:
                    state = (start, state[1], known, spent)
            self._hl_idle[p.pid] = state
            if now - state[1] >= HEADLESS_IDLE_S:
                found.append(h)
        for pid in [k for k in self._hl_idle if k not in seen]:
            del self._hl_idle[pid]
        live = {h.pid for h in found}
        for pid in [k for k in self._hl_termed if k not in live]:
            del self._hl_termed[pid]
        done = []
        for h in found:
            sent = self._hl_termed.get(h.pid)
            if sent and sent[0] != h.command:
                del self._hl_termed[h.pid]
                sent = None
            if sent is None:
                self._send(h.pid, signal.SIGTERM)
                self._hl_termed[h.pid] = (h.command, now)
                done.append(h)
                self._said_headless(h, "TERM")
            elif now - sent[1] >= KILL_AFTER_S:
                self._send(h.pid, signal.SIGKILL)
                self._said_headless(h, "KILL")
        return done

    def _said_headless(self, h: Headless, sig: str) -> None:
        self.log("headless_reaped", pid=h.pid, port=h.port, profile=h.profile[:200], signal=sig, age_s=int(h.age_s))  # fmt: skip

    def _send(self, pid: int, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            self.kill(pid, sig)

    def _said(self, o: Orphan, sig: str) -> None:
        self.log(
            "orphan_killed",
            team=o.team,
            member=o.agent,
            pid=o.pid,
            signal=sig,
            proof=o.proof,
            age_s=int(o.age_s),
            command=o.command[:200],
        )

    def _signal(self, o: Orphan, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            self.kill(o.pid, sig)

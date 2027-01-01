"""THE KEEPER's eyes: one look at every service and at what is going on, all at once and each with a time limit. Nothing here changes
anything. Standard library only, and no syntax newer than Python 3.9 (see ops/keeper.py, which judges what is found)."""

from __future__ import annotations

import contextlib
import fcntl
import http.client
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import keeper_hands  # noqa: E402
import supervise  # noqa: E402
from keeper import Answer  # noqa: E402

LIMIT_S = 5.0
LOCK_S, LSOF_S = 2.0, 3.0  # the try for the database's lock, who has it open: both fit in ALL_S
ALL_S = 12.0  # for all looks together: two limits and a little; later than that we cannot tell
LEVEL_FRESH_S = 180
# bolt: the magic number, then four versions we could speak (5.4, 4.4, 4.3, none). A living Neo4j answers with the one it takes.
BOLT_HELLO = bytes.fromhex("6060b017" + "00000405" + "00000404" + "00000304" + "00000000")
ASK = {
    "hub": "http://127.0.0.1:8700/readyz",
    "neo4j": "bolt://127.0.0.1:7687 http://127.0.0.1:7474/",
    "brain-mcp": "http://127.0.0.1:8710/healthz",
    "brain-indexer": "http://127.0.0.1:8711/healthz",
    "ollama": "http://127.0.0.1:11434/api/version",
    # no address: their sign of life says how they are
    "team-supervisor": "",
    "hub-node": "",
    "librarian": "",
    "resources": "",
}


def address(name: str) -> str:
    """KEEPER_ASK_HUB, KEEPER_ASK_BRAIN_MCP ...: another address (the drill's copy, tests)."""
    return os.environ.get("KEEPER_ASK_" + name.upper().replace("-", "_")) or ASK[name]


def silent_part(s, pid: int) -> str:
    """The part of its sign of life (ops/beats.py) that is older than it may be; "" when all are on time, and when there is
    nothing to judge: no stamp (an older release), or one that this process did not write."""
    try:
        with open(os.path.join(data_dir(), "run", "beats", s.name + ".json")) as f:
            stamp = json.load(f)
        writer, boot, parts = int(stamp["pid"]), stamp["boot"], dict(stamp["parts"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if boot != supervise.boot_session() or not _under(writer, pid):
        return ""
    now = time.monotonic()
    for part, limit in s.parts:
        at = parts.get(part)
        if isinstance(at, (int, float)) and now - at > limit:
            return part
    return ""


def _under(child: int, top: int) -> bool:
    """`child` is `top` or runs under it."""
    up, seen = keeper_hands.parents(), set()
    while child > 1 and child not in seen:
        if child == top:
            return True
        seen.add(child)
        child = up.get(child, 0)
    return False


def web(url: str, limit: float = LIMIT_S) -> str | None:
    """The body of ANY answer, an error page too: whoever answers is alive. None = nothing came back. No proxy, no redirect."""
    u = urlsplit(url)
    con = http.client.HTTPConnection(u.hostname or "", u.port or 80, timeout=limit)
    try:
        con.request("GET", u.path or "/", headers={"Connection": "close"})
        return con.getresponse().read(200_000).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        return None
    finally:
        con.close()


def bolt(host: str, port: int, limit: float = LIMIT_S) -> bool:
    """Does it speak? A frozen program's port still takes the connection (the system does that), so connecting proves nothing."""
    try:
        with socket.create_connection((host, port), timeout=limit) as s:
            s.settimeout(limit)
            s.sendall(BOLT_HELLO)
            return len(s.recv(4)) > 0
    except OSError:
        return False


def stalled(body: str) -> list:
    """(part, whether it ended) for what the hub's /readyz calls late and a restart would cure: a loop that ended, and one that
    stalls. While the disk is full only the ended ones: what is merely late is late because of it, and a hub started anew could
    not write either. An older hub names no `repair`: only the ended ones."""
    try:
        late = json.loads(body).get("late") or []
        full = any(p.get("repair") == "disk" for p in late)
        return [
            (str(p.get("part")), p.get("ended") is True)
            for p in late
            if p.get("ended") is True or (p.get("repair") == "restart" and not full)
        ]
    except (ValueError, AttributeError, TypeError):
        return []


def write_lock_holder(db: str) -> int:
    """The process that holds the write lock of a database in WAL mode (byte 120 of its -shm file), as the system says; 0 when
    nobody does or it cannot be told. The system does not name the asker's own locks, so the keeper has none open by now."""
    if sys.platform == "darwin":  # struct flock: start, len, pid, type, whence
        layout, ask, pid, kind = "qqihh", (120, 1, 0, fcntl.F_WRLCK, 0), 2, 3
    else:  # Linux: type, whence, start, len, pid
        layout, ask, pid, kind = "hhqqi", (fcntl.F_WRLCK, 0, 120, 1, 0), 4, 0
    try:
        with open(db + "-shm", "rb+") as f:
            got = struct.unpack(layout, fcntl.fcntl(f, fcntl.F_GETLK, struct.pack(layout, *ask)))
    except (OSError, struct.error):
        return 0
    return 0 if got[kind] == fcntl.F_UNLCK else got[pid]


def _name_of(pid: int) -> str:
    try:
        out = subprocess.run(  # noqa: S603
            ["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=LSOF_S,
        ).stdout.strip()  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    return os.path.basename(out)[:40]


def held_elsewhere(db: str, hub_pid: int) -> str:
    """The hub says it cannot write. "" = a restart of the hub would cure it: the database takes a writer from outside (so the
    hub's own connection is stuck), or the one that holds the lock is the hub itself (a transaction left open). Otherwise what to
    say: which program holds it, by name only. Nothing is written: the transaction is rolled back."""
    try:
        uri = "file:" + quote(db) + "?mode=rw"  # never creates one
        with contextlib.closing(
            sqlite3.connect(uri, uri=True, timeout=LOCK_S, isolation_level=None)
        ) as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
        return ""
    except sqlite3.Error as e:
        if "locked" not in str(e) and "busy" not in str(e):
            return "The hub cannot write to its database, and the keeper cannot open it either. A restart would not help."
    if holder := write_lock_holder(db):
        if hub_pid and _under(holder, hub_pid):
            return ""
        who = f"It is held by: {_name_of(holder) or 'a program that cannot be named'}. "
    else:  # not a lock the system names: who has the file open at all
        names = _openers(db, hub_pid)
        who = f"It is open in: {', '.join(names)}. " if names else "Which one cannot be seen. "
    return f"Another program holds the hub's database, so nothing can be written. {who}A restart of the hub would not help."


def _openers(db: str, hub_pid: int) -> list:
    """The names of the programs that have the database open and are not the hub's own."""
    try:
        out = subprocess.run(  # noqa: S603
            [os.environ.get("LSOF") or "/usr/sbin/lsof", "+c", "0", "-F", "pc", "--", db, db + "-wal", db + "-shm"],
            capture_output=True, text=True, timeout=LSOF_S,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return []
    names, pid = set(), 0
    for line in out.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("c") and pid != os.getpid() and not (hub_pid and _under(pid, hub_pid)):
            names.add(line[1:][:40])
    return sorted(names)


def data_dir() -> str:
    return os.environ.get("AGENT_INFRA_DATA") or os.path.expanduser(
        "~/Library/Application Support/agent-infra"
    )


def last_deploy() -> str:
    """ "The last deploy was <sha> at <time>. ", from deploy.log; "" when it names none."""
    logs = os.environ.get("AGENT_INFRA_LOGS") or os.path.expanduser("~/Library/Logs/agent-infra")
    try:
        with open(os.path.join(logs, "deploy.log"), "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 20_000))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if found := re.match(r"(\S+) deployed ([0-9a-f]{7,40})\b", line):
            return f"The last deploy was {found.group(2)[:7]} at {found.group(1)}. "
    return ""


def question(name: str, late: list | None = None) -> tuple:
    """(it answers, the fault if it is not well). `late` is given what the hub calls late (`stalled`)."""
    for url in address(name).split():
        u = urlsplit(url)
        if u.scheme == "bolt":
            if not bolt(u.hostname or "", u.port or 7687):
                return False, "silent"
            continue
        body = web(url)
        if body is None:
            return False, "silent"
        if name == "hub" and (found := stalled(body)):
            if late is not None:
                late.extend(found)
            return False, "loop"
    return True, "silent"


def job(label: str) -> tuple:
    """(loaded, or None when launchctl cannot say; the number of its top process, 0 = none)."""
    command = [
        os.environ.get("LAUNCHCTL") or "/bin/launchctl",
        "print",
        f"gui/{os.getuid()}/{label}",
    ]
    try:
        got = subprocess.run(command, capture_output=True, text=True, timeout=LIMIT_S)  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return None, 0
    if got.returncode == 0:
        pid = re.search(r"^\s*pid = (\d+)$", got.stdout, re.MULTILINE)
        return True, int(pid.group(1)) if pid else 0
    # only its own words for "I do not know this job" count as not loaded
    return (False if "could not find service" in (got.stdout + got.stderr).lower() else None), 0


def look(s, agents: str) -> Answer:
    loaded, pid = job(s.label)
    installed = os.path.exists(os.path.join(agents, s.label + ".plist"))
    if not loaded:
        return Answer(loaded=loaded, installed=installed)
    late: list = []
    ok, fault = question(s.name, late)
    what = tell = ""
    parts = tuple(part for part, _ in late)
    if parts and not any(ended for _, ended in late):
        what = f"its loop `{parts[0]}` is late"
    if "database writes" in parts:
        tell = held_elsewhere(os.path.join(data_dir(), "hub", "hub.db"), pid)
    # the keeper's own restarts are not among them: after those it says that a repair did not help
    if n := supervise.flapping(os.path.join(data_dir(), "run"), s.name, keepers=False):
        tell = (
            f"{s.called} keeps restarting: {n} starts in 30 minutes that nobody asked for. {last_deploy()}"
            "One more restart would not help, so I leave it."
        )
    if ok and s.parts and pid and (part := silent_part(s, pid)):
        ok, what = False, f"its part `{part}` has been silent too long"
    elif (
        ok and not pid and not address(s.name)
    ):  # no address to ask and nothing running: it dies at every start
        ok, what = False, "it is loaded and has no process"
    return Answer(
        ok=ok, fault=fault, installed=installed, pid=pid, what=what, late=parts, tell=tell
    )


def look_at_all(table: tuple, agents: str) -> dict:
    """{name: Answer}. A look that does not come back in time is left behind (a daemon thread): we could not tell."""
    found: dict = {}

    def one(s) -> None:
        found[s.name] = look(s, agents)

    threads = [threading.Thread(target=one, args=(s,), daemon=True) for s in table]
    for t in threads:
        t.start()
    end = time.monotonic() + ALL_S
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    return dict(found)


def boot_age(now: float) -> float:
    """Seconds since the Mac started; 0 (too young to judge) when that cannot be read."""
    try:
        out = subprocess.run(  # noqa: S603
            [os.environ.get("SYSCTL") or "/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True, text=True, timeout=LIMIT_S,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return 0.0
    sec = re.search(r"\bsec = (\d+)", out)
    return max(0.0, now - int(sec.group(1))) if sec else 0.0


def load_per_core() -> float:
    return os.getloadavg()[0] / (os.cpu_count() or 1)


def danger(now: float) -> bool:
    """The resource manager's highest level, while what it wrote is fresh."""
    folder = os.environ.get("TEAMS_STATE_DIR") or os.path.expanduser("~/.local/state/agent-teams")
    path = os.path.join(folder, "resources.json")
    try:
        if not 0 <= now - os.stat(path).st_mtime < LEVEL_FRESH_S:
            return False
        with open(path) as f:
            return json.load(f)["level"]["name"] == "danger"
    except (OSError, ValueError, KeyError, TypeError):
        return False

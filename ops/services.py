"""Health of the services around the hub (TASK-079): hub-node, mini-worker, the daily selftest, the newest backup, our Neo4j
LaunchAgent and tailscaled. Read-only, fast, no secrets, never a Claude run.

One set of row builders is shared by `prod.sh status` (ops.health, sync, may ask launchd) and the console status bar (async,
from its own DB handle, NEVER a subprocess on a request path: it passes `loaded=None`, "unknown"). The builders take plain
facts and return a Row; the gatherers below only collect the facts. Only fixed, validated fields ever reach a row's detail:
ages, counts, PASS/FAIL, a short error code; never a path, a token or free text from the DB."""

from __future__ import annotations

import json
import plistlib
import re
import shutil
import socket
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ops.paths import Layout

OK, WARN, DOWN, OFF = "ok", "warn", "down", "off"
NODE_STALE_S = 180.0
WAKE_OLD_S = (
    86400.0  # a failed wake older than this is history on a connected node, not a problem now
)
SELFTEST_STALE_H = 36.0
BACKUP_WARN_H, BACKUP_DOWN_H = 30.0, 72.0
DEFAULT_CAP = 30
DAY_S = 86400.0
WAKE_PENDING = "pending"  # == hub.delivery.wake.WAKE_PENDING (not imported: ops stays light; tests/ops/test_services.py pins them equal)
WAKE_PENDING_S = 120.0
# A ring put off because the agent is at work, not a failed one: it is rung again (hub_node's words, hub/delivery's too_soon).
DEFERRED_WAKE = frozenset({"pane_busy", "pane_compacting", "pane_person_typing", "too_soon"})
LABELS = {
    "hub-node": "com.agent-infra.hub-node",
    "mini-worker": "com.agent-infra.mini-worker",
    "selftest": "com.agent-infra.selftest",
    "tailscaled": "com.agent-infra.tailscaled",
    "neo4j-agent": "com.agent-infra.neo4j",
    "librarian": "com.agent-infra.librarian",
}
BACKUP_NAME = re.compile(r"^hub-(\d{8}T\d{6}Z)\.db$")
SELFTEST_LINE = re.compile(
    r"^selftest (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC: (PASS|FAIL) \((\d+)/(\d+)\)"
)
CODE = re.compile(r"^[a-z0-9_]{1,32}$")

# The DB facts (the same SQL for the sync and the async gatherer).
NODE_SQL = (
    "SELECT a.id AS id, p.connected AS connected, p.heartbeat_at AS heartbeat_at FROM agents a"
    " JOIN presence p ON p.agent_id=a.id WHERE a.id LIKE 'node-%' AND a.revoked_at IS NULL"
)
LIBRARIAN_SQL = (  # the Brain librarian's fixed hub identity (TASK-097) and its presence
    "SELECT a.id AS id, a.wake AS wake, p.status AS status, p.heartbeat_at AS heartbeat_at FROM agents a"
    " LEFT JOIN presence p ON p.agent_id=a.id WHERE a.id='librarian' AND a.revoked_at IS NULL"
)
WAKE_SQL = (
    "SELECT at, ok, error FROM wake_log WHERE type IN ('resume','tmux') ORDER BY at DESC LIMIT 1"
)
TASK_SQL = (
    "SELECT state, updated_at FROM tasks WHERE assignee_id='mini-worker'"
    " AND state IN ('completed','failed','canceled') ORDER BY updated_at DESC LIMIT 1"
)
SELFTEST_SQL = (
    "SELECT body, created_at FROM messages WHERE room_id='room-ops' AND sender_id='selftest'"
    " ORDER BY seq DESC LIMIT 1"
)


@dataclass(frozen=True)
class Row:
    name: str
    state: str  # ok | warn | down | off
    detail: str


def parse_ts(ts: Any) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def age(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "never"
    s = max(0, int((now - then).total_seconds()))
    if s < 90:
        return f"{s} s ago"
    if s < 5400:
        return f"{round(s / 60)} m ago"
    if s < 172800:
        return f"{round(s / 3600)} h ago"
    return f"{s // 86400} d ago"


# ---------------------------------------------------------------- row builders (pure)
# launchd `state =` values of a KeepAlive job between exit and respawn (a few seconds, up to the 10 s ThrottleInterval): not a
# failure to report as DOWN. A job that is simply "not running" with no respawn pending still is (TASK-089).
RESTARTING = frozenset({"spawn scheduled", "waiting", "inactive"})


def restarting(name: str, loaded: str | None) -> Row | None:
    if loaded in RESTARTING:
        return Row(name, WARN, f"restarting (launchd: {loaded}); DOWN only if it stays that way")
    return None


def not_loaded(name: str, installed: bool, loaded: str | None, known: bool) -> Row | None:
    """The common launchd verdict. `known` = launchd was asked. Returns a Row to stop, or None to carry on."""
    if not installed and not (known and loaded):
        return Row(name, OFF, "not installed")
    if known and loaded is None:
        return Row(
            name,
            DOWN,
            f"installed but not loaded in launchd: integrations/launchd/install-{name}.sh",
        )
    if known and loaded not in ("running", "loaded"):
        return restarting(name, loaded) or Row(name, DOWN, f"launchd state: {loaded}")
    return None


def node_row(
    installed: bool,
    loaded: str | None,
    known: bool,
    nodes: list[dict[str, Any]] | None,
    wake: dict[str, Any] | None,
    now: datetime,
) -> Row:
    name = "hub-node"
    if nodes is None and not installed:
        return Row(name, OFF, "not installed")
    stop = not_loaded(name, installed or bool(nodes), loaded, known)
    if stop:
        return stop
    if nodes is None:
        return Row(name, WARN, "hub db unreadable")
    live = [n for n in nodes if n["connected"] or _fresh(n["heartbeat_at"], now)]
    if not live:
        return Row(
            name,
            DOWN,
            "not connected to the hub" + (f" ({len(nodes)} node agent(s))" if nodes else ""),
        )
    names = ", ".join(sorted(str(n["id"]) for n in live)[:3])
    detail = f"connected ({names}; {len(live)}/{len(nodes)} node agents)"
    w = None
    if wake and not wake["ok"] and wake["error"] == WAKE_PENDING:
        # the dispatcher logs a node wake as ok=0 / "pending" until the node's result arrives (a minute at most: after that it
        # records "no_result"): this is a wake in flight, not a failed one (TASK-089); one that stays pending is a lost result
        since = parse_ts(wake["at"])
        in_flight = since is not None and (now - since).total_seconds() < WAKE_PENDING_S
        detail += f"; last wake {'in flight' if in_flight else 'got no result'} {age(since, now)}"
        return Row(name, OK if in_flight or _old_wake(since, now) else WARN, detail)
    if wake and str(wake["error"] or "") in DEFERRED_WAKE:
        detail += f"; last wake put off (the agent is busy) {age(parse_ts(wake['at']), now)}"
    elif wake:
        code = str(wake["error"] or "")
        w = (
            bool(wake["ok"]),
            code if CODE.match(code) else ("error" if code else ""),
            parse_ts(wake["at"]),
        )
        detail += f"; last wake {'ok' if w[0] else 'FAILED' + (f' ({w[1]})' if w[1] else '')} {age(w[2], now)}"
    else:
        detail += "; no wake yet"
    return Row(name, WARN if w and not w[0] and not _old_wake(w[2], now) else OK, detail)


def _old_wake(at: datetime | None, now: datetime) -> bool:
    return at is not None and (now - at).total_seconds() > WAKE_OLD_S


def _idle_since_start(agent: dict[str, Any], started: datetime | None) -> bool:
    """THIS session took the identity (the hub heard it since the session was made, and it was not signed off) and can be
    woken. A session that failed to (folder trust, a refused or held identity) has only an older heartbeat."""
    beat = parse_ts(agent.get("heartbeat_at"))
    try:
        kind = json.loads(agent.get("wake") or "{}").get("type")
    except (ValueError, AttributeError):
        return False
    return bool(
        agent.get("status") == "offline" and kind == "tmux" and beat and started and beat >= started
    )


def librarian_row(
    installed: bool,
    loaded: str | None,
    known: bool,
    agent: dict[str, Any] | None,
    db_ok: bool,
    tmux_up: bool | None,
    now: datetime,
    started: datetime | None = None,
) -> Row:
    """The Brain librarian (TASK-097): LaunchAgent (the 60 s watchdog) + tmux session `librarian` + hub agent `librarian`.
    `agent` = {status, heartbeat_at, wake} | None (no such agent); `tmux_up` None = not checked (the console never runs tmux);
    `started` = when that tmux session was made.
    OFF until installed; a missing session or presence is WARN (the watchdog restarts it), a missing LaunchAgent DOWN."""
    name = "librarian"
    live = bool(agent and agent.get("status") not in (None, "offline", "away"))
    if not installed and not (known and loaded):
        if live:
            return Row(
                name,
                WARN,
                "session is up but there is no watchdog: integrations/launchd/install-librarian.sh",
            )
        return Row(name, OFF, "not installed (integrations/launchd/install-librarian.sh)")
    stop = not_loaded(name, installed, loaded, known)
    if stop:
        return stop
    if not db_ok:
        return Row(name, WARN, "hub db unreadable")
    if agent is None:
        return Row(
            name,
            WARN,
            "no hub agent `librarian`: scripts/prod.sh hub agent create librarian --kind claude_code --tier local",
        )
    if tmux_up is False:
        return Row(
            name,
            WARN,
            "tmux session `librarian` is not running; the watchdog starts it within ~60 s",
        )
    seen = age(parse_ts(agent.get("heartbeat_at")), now)
    if not live and tmux_up and _idle_since_start(agent, started):
        # nothing heartbeats for a session that waits at its prompt: presence goes offline although all is well
        return Row(
            name,
            OK,
            f"tmux session up; idle (seen {seen}), woken through tmux when a message arrives",
        )
    if not live:
        return Row(
            name,
            WARN,
            f"hub presence {agent.get('status') or 'offline'} (seen {seen}); first start: tmux attach -t librarian, accept the folder trust",
        )
    where = "tmux session up; " if tmux_up else ""
    return Row(name, OK, f"{where}hub presence {agent['status']} (seen {seen})")


def _fresh(hb: Any, now: datetime) -> bool:
    t = parse_ts(hb)
    return bool(t and (now - t).total_seconds() < NODE_STALE_S)


def runs_in_window(runs: list[float], now_epoch: float) -> int:
    return sum(1 for t in runs if t > now_epoch - DAY_S)


def worker_row(
    installed: bool,
    loaded: str | None,
    known: bool,
    ledger: dict[str, Any] | None,
    last_task: dict[str, Any] | None,
    now: datetime,
) -> Row:
    """ledger = {"runs": [epoch, ...], "cap": int} | {"error": True} | None (no file yet)."""
    name = "mini-worker"
    stop = not_loaded(name, installed, loaded, known)
    if stop:
        if stop.state == OFF:  # TASK-133: retired on purpose; absent is normal, never a failure
            return Row(name, OFF, "retired (not installed)")
        return stop
    cap = int((ledger or {}).get("cap") or DEFAULT_CAP)
    if ledger and ledger.get("error"):
        return Row(name, WARN, "run ledger unreadable (the worker counts it as FULL)")
    n = runs_in_window(list((ledger or {}).get("runs", [])), now.timestamp())
    detail = f"runs {n}/{cap} in 24 h"
    if last_task:
        detail += f"; last task {last_task['state']} {age(parse_ts(last_task['updated_at']), now)}"
    else:
        detail += "; no task finished yet"
    if n >= cap:
        return Row(name, WARN, detail + ": cap reached, it claims nothing until runs age out")
    if last_task and last_task["state"] == "failed":
        return Row(name, WARN, detail)
    return Row(name, OK, detail)


def selftest_row(
    installed: bool,
    loaded: str | None,
    known: bool,
    line: dict[str, Any] | None,
    now: datetime,
) -> Row:
    name = "selftest"
    if not installed and line is None:
        return Row(name, OFF, "not installed")
    if known and installed and loaded is None:
        return Row(
            name, DOWN, "installed but not loaded: integrations/launchd/install-selftest.sh --load"
        )
    if line is None:
        return Row(name, WARN, "no run yet (posts one line to #ops at 04:30)")
    m = SELFTEST_LINE.match(str(line["body"] or ""))
    when = parse_ts(line["created_at"])
    if not m:
        return Row(name, WARN, "last #ops line is not in the expected shape")
    detail = f"{m.group(2)} ({m.group(3)}/{m.group(4)}) {age(when, now)}"
    if m.group(2) != "PASS":
        # WARN, never DOWN: this row reports OTHER checks (a flaky demo, a stale drill). A DOWN here would make `prod.sh status`
        # exit 1, dod-check and drill-restart require that exit 0, and the daily selftest runs dod-check: it would FAIL forever
        # (eng1's M1 on TASK-079). DOWN stays only for "installed but not loaded".
        return Row(name, WARN, detail)
    if when is None or (now - when).total_seconds() > SELFTEST_STALE_H * 3600:
        return Row(name, WARN, detail + ": did it stop running?")
    return Row(name, OK, detail)


def backup_row(newest: datetime | None, now: datetime) -> Row:
    name = "backup"
    if (
        newest is None
    ):  # a fresh install has none yet: not a failing status (DOWN only when one existed and went stale)
        return Row(name, WARN, "no backup yet (scripts/prod.sh backup)")
    hours = (now - newest).total_seconds() / 3600
    detail = f"newest {age(newest, now)}"
    if hours > BACKUP_DOWN_H:
        return Row(name, DOWN, detail)
    return Row(name, WARN if hours > BACKUP_WARN_H else OK, detail)


def neo4j_agent_row(installed: bool, loaded: str | None, known: bool) -> Row:
    name = "neo4j-agent"
    if known:
        if loaded == "running":
            return Row(name, OK, "com.agent-infra.neo4j loaded and running (KeepAlive)")
        if loaded and loaded.startswith("crash loop"):
            return Row(
                name,
                DOWN,
                f"com.agent-infra.neo4j is {loaded}: see ~/Library/Logs/agent-infra/neo4j.log",
            )
        if loaded:
            return restarting(name, loaded) or Row(
                name, WARN, f"com.agent-infra.neo4j is loaded but launchd says it is '{loaded}'"
            )
        return Row(
            name,
            WARN,
            "Neo4j is not under our agent (brew services?): integrations/launchd/install-neo4j-agent.sh",
        )
    if installed:
        return Row(name, OK, "com.agent-infra.neo4j installed")
    return Row(name, WARN, "our Neo4j agent is not installed (brew services?)")


def tailscaled_row(installed: bool, loaded: str | None, known: bool, socket_ok: bool | None) -> Row:
    name = "tailscaled"
    if not installed and not socket_ok:
        return Row(name, OFF, "not installed (userspace tailscaled)")
    if known and loaded is None:
        return Row(
            name, DOWN, "installed but not loaded: integrations/launchd/install-tailscaled.sh"
        )
    if known and loaded not in ("running", "loaded"):
        return restarting(name, loaded) or Row(name, DOWN, f"launchd state: {loaded}")
    if socket_ok is False or (
        not known and socket_ok is None
    ):  # no launchd to ask: the socket is the proof
        return Row(
            name,
            DOWN,
            "its socket does not answer" if socket_ok is False else "no socket: not running",
        )
    return Row(name, OK, "running" if known else "socket answers")


# ---------------------------------------------------------------- facts (shared pieces)
def plist_env(path: Path) -> dict[str, str]:
    try:
        with path.open("rb") as f:
            d = plistlib.load(f)
        env = d.get("EnvironmentVariables", {})
        return {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def ledger_facts(lay: Layout, env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The mini-worker's run ledger (path and cap from its LaunchAgent plist, like the worker itself)."""
    penv = plist_env(lay.agents / f"{LABELS['mini-worker']}.plist")
    e = env if env is not None else {}
    state = e.get("HUB_WORKER_STATE_FILE") or penv.get("HUB_WORKER_STATE_FILE")
    path = (
        Path(state).expanduser()
        if state
        else lay.home / ".local" / "state" / "agent-hub" / "worker-runs.json"
    )
    cap_raw = e.get("HUB_WORKER_MAX_RUNS_PER_DAY") or penv.get("HUB_WORKER_MAX_RUNS_PER_DAY") or ""
    cap = int(cap_raw) if cap_raw.isdigit() and int(cap_raw) > 0 else DEFAULT_CAP
    try:
        if path.stat().st_size > 1_000_000:
            return {"error": True, "cap": cap}
        raw = json.loads(path.read_text())
        runs = [float(x) for x in raw["runs"]]
    except FileNotFoundError:
        return {"runs": [], "cap": cap}
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": True, "cap": cap}
    return {"runs": runs, "cap": cap}


def newest_backup_time(directory: Path) -> datetime | None:
    try:
        stamps = [m.group(1) for f in directory.iterdir() if (m := BACKUP_NAME.match(f.name))]
    except OSError:
        return None
    if not stamps:
        return None
    return datetime.strptime(max(stamps), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def tailscaled_socket_ok(lay: Layout, timeout: float = 0.7) -> bool | None:
    """None = no socket file (not installed / never started); else whether something answers on it."""
    sock = lay.data / "tailscale" / "tailscaled.sock"
    if not sock.exists():
        return None
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(str(sock))
        return True
    except OSError:
        return False
    finally:
        s.close()


def installed(lay: Layout, key: str) -> bool:
    return (lay.agents / f"{LABELS[key]}.plist").is_file()


# ---------------------------------------------------------------- the sync gatherer (prod.sh status)
Runner = Callable[[list[str], float], tuple[int, str]]


def run_cmd(argv: list[str], timeout: float) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def launchd_state(label: str, uid: int, run: Runner = run_cmd) -> str | None:
    """'running' (state = running, or a pid) | 'loaded' (no state line) | the WHOLE `state =` value otherwise ('not running',
    'waiting', 'spawn scheduled': never just its first word) | None = not loaded."""
    rc, out = run(["launchctl", "print", f"gui/{uid}/{label}"], 5)
    if rc != 0:
        return None
    m = re.search(r"^\s*state = (.+?)\s*$", out, re.M)
    if m and m.group(1) == "running":
        return "running"
    if re.search(r"^\s*pid = \d+", out, re.M):
        return "running"
    if m and m.group(1) in RESTARTING:
        # between exit and respawn a healthy job and a crash-looping one look the same; the last exit code tells them apart
        e = re.search(r"^\s*last exit code = (\d+)", out, re.M)
        if e and int(e.group(1)) != 0:
            return f"crash loop (last exit {e.group(1)})"
    return "loaded" if not m else m.group(1)


def librarian_tmux_up(run: Runner | None) -> bool | None:
    """Does the tmux session `librarian` exist (exact name)? None = not asked / no tmux on the PATH."""
    tmux = shutil.which("tmux")
    if run is None or not tmux:
        return None
    rc, _ = run([tmux, "has-session", "-t", "=librarian"], 3)
    return rc == 0


def librarian_tmux_started(run: Runner | None) -> datetime | None:
    """When the tmux session `librarian` was made; None = cannot be told."""
    tmux = shutil.which("tmux")
    if run is None or not tmux:
        return None
    rc, out = run([tmux, "display-message", "-p", "-t", "=librarian:", "#{session_created}"], 3)
    return (
        datetime.fromtimestamp(int(out.strip()), UTC) if rc == 0 and out.strip().isdigit() else None
    )


def _ro(db_path: Path) -> sqlite3.Connection | None:
    try:
        c = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
        c.row_factory = sqlite3.Row
        return c
    except (sqlite3.Error, OSError):
        return None


def gather(
    lay: Layout,
    now: datetime | None = None,
    uid: int = 0,
    run: Runner | None = run_cmd,
    env: dict[str, str] | None = None,
) -> list[Row]:
    """All six rows for `prod.sh status`. `run=None` = do not ask launchd (loaded unknown)."""
    now = now or datetime.now(UTC)
    known = run is not None

    def ld(key: str) -> str | None:
        return launchd_state(LABELS[key], uid, run) if run is not None else None

    nodes = wake = task = line = None
    lib_agent = None
    lib_ok = False
    db_ok = False
    conn = _ro(lay.hub_db) if lay.hub_db.is_file() else None
    if conn is not None:
        try:
            nodes = [dict(r) for r in conn.execute(NODE_SQL)]
            w = conn.execute(WAKE_SQL).fetchone()
            t = conn.execute(TASK_SQL).fetchone()
            s = conn.execute(SELFTEST_SQL).fetchone()
            wake, task, line = (dict(x) if x else None for x in (w, t, s))
            db_ok = True
        except sqlite3.Error:
            nodes = None
        try:  # its own query: a schema surprise here must not blank the other rows
            lrow = conn.execute(LIBRARIAN_SQL).fetchone()
            lib_agent, lib_ok = (dict(lrow) if lrow else None), True
        except sqlite3.Error:
            lib_ok = False
        finally:
            conn.close()
    if not db_ok:
        nodes = None
    lib_up = librarian_tmux_up(run) if installed(lay, "librarian") else None
    return [
        node_row(installed(lay, "hub-node"), ld("hub-node"), known, nodes, wake, now),
        worker_row(
            installed(lay, "mini-worker"),
            ld("mini-worker"),
            known,
            ledger_facts(lay, env),
            task,
            now,
        ),
        selftest_row(installed(lay, "selftest"), ld("selftest"), known, line, now),
        backup_row(newest_backup_time(lay.backups), now),
        neo4j_agent_row(installed(lay, "neo4j-agent"), ld("neo4j-agent"), known),
        tailscaled_row(
            installed(lay, "tailscaled"), ld("tailscaled"), known, tailscaled_socket_ok(lay)
        ),
        librarian_row(
            installed(lay, "librarian"),
            ld("librarian"),
            known,
            lib_agent,
            db_ok and lib_ok,
            lib_up,
            now,
            started=librarian_tmux_started(run) if lib_up else None,
        ),
    ]

"""Phase 3b live proof (TASK-061): a CLOSED Claude Code session is resumed by hub-node when it is DMed.

    HUB_TOKEN_ADMIN=... uv run python scripts/demo_resume.py [--keep] [--close kill|window] [--timeout-s 180]
    (or scripts/demo-resume.sh, which finds the token for you). Run it ON THE MINI, by the owner.

Timeline: (1) start a fresh interactive Claude Code session in a detached tmux session through the normal path (the
agent-hub plugin's SessionStart hook spawns the session agent with the launcher token, writes the session record and
registers a `resume` wake); (2) close it; (3) wait until the hub no longer counts it as listening; (4) DM it
RESUME-<random marker> as the admin; PASS = the same agent replies with the marker (hub-node woke it); (5) clean up.

The marker is NOT in the session's brief: only the DM carries it, so a reply with it proves the resumed run read the DM.
`--close kill` (default) SIGKILLs the claude process: the way a crash, a closed lid or a killed terminal ends a session.
`--close window` kills the tmux session (SIGHUP): Claude may then run its SessionEnd hook, which revokes the session agent
and deletes its record; in that case the demo reports plainly that a cleanly ended session is NOT resumable.
Exit 0 = PASS, 1 = FAIL, 2 = setup error. Costs two short Claude Code turns. The token comes from the environment only and
is never printed. Only this run's own session id / tmux session / agent are touched."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

LIVE_GRACE_S = (
    75.0  # hub.delivery.wake.LIVE_GRACE_S: a heartbeat this recent counts as "listening": no wake
)
QUIET_S = LIVE_GRACE_S + 8.0
ALLOWED_TOOLS = "mcp__plugin_agent-hub_hub__*"
BRIEF = (
    "You are a hub demo agent. Right now do nothing except reply with the single word ready. Later, if you receive a "
    "hub direct message containing a token that starts with RESUME- (for example RESUME-AB12CD), reply to its sender "
    "by direct message with exactly that token and nothing else. Ignore every other message."
)
SID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
AGENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def hub_env() -> list[str]:
    """tmux runs claude WITHOUT a shell, so ~/.zshenv (HUB_REPO, HUB_MACHINE) is not read: pass them through, or the
    plugin's SessionStart hook looks up the launcher token under the wrong Keychain account and never registers."""
    return [
        f"{k}={os.environ[k]}" for k in ("HUB_REPO", "HUB_MACHINE", "HUB_URL") if os.environ.get(k)
    ]


class SetupError(Exception):
    """Something the demo needs is missing (exit 2)."""


class Ops(Protocol):
    def spawn(self, session_id: str) -> None: ...
    def pane_tail(self) -> str: ...
    def session_record(self, session_id: str) -> dict[str, Any] | None: ...
    def agent(self, agent_id: str) -> dict[str, Any] | None: ...
    def close(self, mode: str) -> None: ...
    def pane_alive(self) -> bool: ...
    def send_dm(self, agent_id: str, text: str) -> str: ...
    def replies(self, agent_id: str) -> list[str]: ...
    def wake_rows(self, agent_id: str) -> list[dict[str, Any]] | None: ...
    def cleanup(self, agent_id: str | None, session_id: str) -> list[str]: ...


@dataclass
class Report:
    marker: str
    timeline: list[tuple[float, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    agent_id: str | None = None

    @property
    def verdict(self) -> str:
        return "PASS" if not self.problems else "FAIL"


def _age_s(ts: str | None, now: datetime) -> float | None:
    if not ts:
        return None
    try:
        return (now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return None


def run_demo(
    ops: Ops,
    *,
    close_mode: str = "kill",
    online_timeout_s: float = 120.0,
    quiet_timeout_s: float = 240.0,
    timeout_s: float = 180.0,
    keep: bool = False,
    poll_s: float = 3.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Report:
    marker = "RESUME-" + secrets.token_hex(3).upper()
    d = Report(marker=marker)
    t0 = clock()

    def mark(what: str) -> None:
        d.timeline.append((clock() - t0, what))

    sid = str(uuid.uuid4())
    try:
        # ---- 1. spawn through the normal path ------------------------------------------------------
        ops.spawn(sid)
        mark("started a Claude Code session in tmux (plugin path)")
        rec, deadline = None, clock() + online_timeout_s
        while clock() < deadline and rec is None:
            rec = ops.session_record(sid)
            if rec is None:
                sleep(poll_s)
        agent_id = str((rec or {}).get("agent_id") or "")
        if rec is None or not AGENT.fullmatch(agent_id):
            d.problems.append(
                "the session never registered (no session record): plugin not installed/enabled, launcher token missing, "
                "or the folder-trust / login prompt is waiting in the tmux pane. Pane tail: "
                + ops.pane_tail()
            )
            return d
        d.agent_id = agent_id
        mark(
            f"session registered as {agent_id}; session record written (wake registration follows it)"
        )
        idle_seen = 0
        while clock() < deadline:
            a = ops.agent(agent_id)
            st = ((a or {}).get("presence") or {}).get("status")
            idle_seen = idle_seen + 1 if st == "idle" else 0
            if idle_seen >= 2 and (clock() - t0) > 8:
                break
            sleep(poll_s)
        else:
            d.problems.append("the session never settled to idle (its first turn did not finish)")
            return d
        mark("session online and idle (first turn done)")
        wr = ops.wake_rows(agent_id)
        before = len(wr) if wr is not None else None

        # ---- 2. close it ---------------------------------------------------------------------------
        ops.close(close_mode)
        gone_by = clock() + 20
        while ops.pane_alive() and clock() < gone_by:
            sleep(1.0)
        if ops.pane_alive():
            d.problems.append("the tmux session did not exit after the close")
            return d
        mark(f"closed ({close_mode}): the tmux session is gone")
        # what a clean close would have destroyed: report it before we rely on it
        if ops.session_record(sid) is None or ops.agent(agent_id) is None:
            d.problems.append(
                "the close ended the session CLEANLY: its SessionEnd hook revoked the session agent and deleted its "
                "record, so there is nothing to resume (only an abrupt end, --close kill, leaves a resumable session)"
            )
            return d
        mark("after the close: session record and agent still present (resumable)")
        qdl = clock() + quiet_timeout_s
        while clock() < qdl:
            a = ops.agent(agent_id) or {}
            p = a.get("presence") or {}
            age = _age_s(p.get("heartbeat_at"), now())
            if not p.get("connected") and (age is None or age > QUIET_S):
                break
            sleep(poll_s)
        else:
            d.problems.append(
                "the hub still counts the closed session as listening (heartbeat/stream) after the wait"
            )
            return d
        mark("hub no longer counts it as listening (a DM now rings the wake)")

        # ---- 3. DM it ------------------------------------------------------------------------------
        ops.send_dm(agent_id, marker)
        sent_at = clock()
        mark(f"DM {marker} sent as the admin")
        woke, ran, replied = False, False, False
        rdl = sent_at + timeout_s
        while clock() < rdl and not replied:
            rows = ops.wake_rows(agent_id)
            if rows is not None and not woke and len(rows) > (before or 0):
                woke = True
                last = rows[-1]
                mark(
                    f"wake_log: {last.get('type')} ok={bool(last.get('ok'))} {last.get('error') or ''}".rstrip()
                )
            st = ((ops.agent(agent_id) or {}).get("presence") or {}).get("status")
            if not ran and st in ("busy", "idle") and clock() - sent_at > 2:
                ran = True
                mark(f"agent presence {st} again (hub-node started it)")
            for text in ops.replies(agent_id):
                if marker in text:
                    replied = True
                    mark("reply DM containing the marker received from the same agent id")
                    if text.strip() != marker:
                        d.notes.append("the reply carried more than the bare marker")
            if not replied:
                sleep(poll_s)
        if not replied:
            d.problems.append(
                f"no reply with the marker within {timeout_s:.0f}s"
                + (
                    " (a resume wake WAS logged: the resumed run did not answer)"
                    if woke
                    else " and no wake_log row seen"
                )
            )
        elif wr is None:
            d.notes.append(
                "wake_log not checked (no readable HUB_DB_PATH): the reply itself is the proof"
            )
    finally:
        if keep:
            d.notes.append(
                f"--keep: left tmux session, session record and agent {d.agent_id or '-'} in place"
            )
        else:
            for line in ops.cleanup(d.agent_id, sid):
                d.notes.append("cleanup: " + line)
    return d


def render(d: Report) -> str:
    out = [f"marker {d.marker}  agent {d.agent_id or '-'}", ""]
    out += [f"  +{t:6.1f}s  {w}" for t, w in d.timeline]
    out += [""] + [f"  note: {n}" for n in d.notes]
    out += ["", d.verdict + ("" if not d.problems else ": " + "; ".join(d.problems))]
    return "\n".join(out)


# ======================================================================== the real thing
class RealOps:
    def __init__(self, url: str, token: str, *, cwd: Path, claude: str, tmux: str, session_dir: Path,
                 db_path: Path | None) -> None:  # fmt: skip
        self.url, self._token, self.cwd, self.claude, self.tmux = (
            url.rstrip("/"),
            token,
            cwd,
            claude,
            tmux,
        )
        self.session_dir, self.db_path = session_dir, db_path
        self.name = "demo-resume-" + secrets.token_hex(3)
        self.me = ""

    # -- hub REST (stdlib only; the token goes in a header, never into output)
    def _api(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        req = urllib.request.Request(
            self.url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
            headers={"authorization": f"Bearer {self._token}", "content-type": "application/json"},
        )  # fmt: skip
        try:
            with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 (loopback/https checked in main)
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise SetupError(f"hub {method} {path.split('?')[0]} -> HTTP {e.code}") from None
        except OSError as e:
            raise SetupError(f"hub unreachable: {type(e).__name__}") from None
        return json.loads(raw) if raw else {}

    def whoami(self, me: str) -> str:
        """The admin's own agent id (a DM room is named after it); also proves the hub and the token work."""
        if self._api("GET", "/v1/agents/" + urllib.parse.quote(me, safe="")) is None:
            raise SetupError(f"no agent {me!r} on the hub (pass --me)")
        self.me = me
        return me

    def spawn(self, session_id: str) -> None:
        argv = [self.tmux, "new-session", "-d", "-s", self.name, "-c", str(self.cwd),
                "env", "HUB_WAKE_TYPE=resume", *hub_env(), self.claude, "--session-id", session_id,
                "--allowedTools", ALLOWED_TOOLS, "--", BRIEF]  # `--`: --allowedTools is variadic and would swallow the brief  # fmt: skip
        r = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False)  # noqa: S603
        if r.returncode != 0:
            raise SetupError("tmux could not start the session: " + (r.stderr.strip()[:200] or "?"))

    def pane_tail(self) -> str:
        r = subprocess.run([self.tmux, "capture-pane", "-p", "-t", f"={self.name}:"],  # noqa: S603
                           capture_output=True, text=True, timeout=10, check=False)  # fmt: skip
        lines = [x.strip() for x in r.stdout.splitlines() if x.strip()]
        return " | ".join(lines[-6:])[:400] or "(pane gone)"

    def session_record(self, session_id: str) -> dict[str, Any] | None:
        p = self.session_dir / f"{session_id}.session.json"
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            return None
        return rec if isinstance(rec, dict) else None

    def agent(self, agent_id: str) -> dict[str, Any] | None:
        return self._api("GET", "/v1/agents/" + urllib.parse.quote(agent_id, safe=""))

    def _pane_pid(self) -> int | None:
        r = subprocess.run([self.tmux, "list-panes", "-t", f"={self.name}:", "-F", "#{pane_pid}"],  # noqa: S603
                           capture_output=True, text=True, timeout=10, check=False)  # fmt: skip
        try:
            return int(r.stdout.split()[0])
        except (IndexError, ValueError):
            return None

    def close(self, mode: str) -> None:
        if mode == "kill":
            pid = self._pane_pid()
            if pid:
                os.kill(
                    pid, 9
                )  # `env` exec'd claude: the pane process IS claude; SIGKILL = no SessionEnd hook
        else:
            subprocess.run(
                [self.tmux, "kill-session", "-t", f"={self.name}"],
                capture_output=True,
                timeout=10,
                check=False,
            )  # noqa: S603

    def pane_alive(self) -> bool:
        r = subprocess.run(
            [self.tmux, "has-session", "-t", f"={self.name}"],
            capture_output=True,
            timeout=10,
            check=False,
        )  # noqa: S603
        return r.returncode == 0

    def _room(self, agent_id: str) -> str:
        lo, hi = sorted((self.me, agent_id))
        return f"dm:{lo}:{hi}"

    def send_dm(self, agent_id: str, text: str) -> str:
        sent = self._api(
            "POST", f"/v1/dm/{urllib.parse.quote(agent_id, safe='')}/messages", {"body": text}
        )
        return str((sent or {}).get("id", ""))

    def replies(self, agent_id: str) -> list[str]:
        h = (
            self._api(
                "GET",
                f"/v1/rooms/{urllib.parse.quote(self._room(agent_id), safe='')}/messages?limit=30",
            )
            or {}
        )
        return [
            str(m.get("content", ""))
            for m in h.get("messages", [])
            if (m.get("from") or {}).get("id") == agent_id
        ]

    def wake_rows(self, agent_id: str) -> list[dict[str, Any]] | None:
        if not self.db_path or not self.db_path.is_file():
            return None
        try:
            con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=3)
            try:
                rows = con.execute(
                    "SELECT type, ok, error FROM wake_log WHERE agent_id=? AND type != 'suppressed' ORDER BY at",
                    (agent_id,),
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return None
        return [{"type": r[0], "ok": r[1], "error": r[2]} for r in rows]

    def cleanup(self, agent_id: str | None, session_id: str) -> list[str]:
        done = []
        if self.pane_alive():
            self.close("window")
            done.append("tmux session killed")
        if agent_id and AGENT.fullmatch(agent_id):
            try:
                self._api("DELETE", "/v1/agents/" + urllib.parse.quote(agent_id, safe=""))
                done.append(f"agent {agent_id} revoked")
            except SetupError as e:
                done.append(f"could not revoke {agent_id}: {e}")
        if SID.fullmatch(session_id):
            for name in (f"{session_id}.session.json", f"{session_id}.token"):
                p = self.session_dir / name
                if p.exists():
                    p.unlink()
                    done.append(f"removed {name}")
        return done or ["nothing to clean"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument(
        "--url", default=os.environ.get("HUB_URL", "http://127.0.0.1:8700").removesuffix("/mcp")
    )
    ap.add_argument(
        "--timeout-s", type=float, default=180.0, help="how long to wait for the reply after the DM"
    )
    ap.add_argument("--close", choices=("kill", "window"), default="kill")
    ap.add_argument("--me", default="ayman", help="the admin agent id the token belongs to")
    ap.add_argument(
        "--keep", action="store_true", help="leave the demo session agent, tmux session and record"
    )
    ap.add_argument(
        "--cwd",
        default=str(Path(__file__).resolve().parents[1]),
        help="project dir for the demo session",
    )
    ap.add_argument("--claude", default=shutil.which("claude") or "")
    ap.add_argument("--tmux", default=shutil.which("tmux") or "")
    a = ap.parse_args(argv)
    u = urllib.parse.urlsplit(a.url)
    if not (
        u.scheme == "https"
        or (u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1"))
    ):
        print(
            "--url must be https or http on a loopback host (the owner token is sent in a header)",
            file=sys.stderr,
        )
        return 2
    token = os.environ.get("HUB_TOKEN_ADMIN", "")
    if not token:
        print(
            "set HUB_TOKEN_ADMIN (an admin token; never pass it on the command line)",
            file=sys.stderr,
        )
        return 2
    if not a.claude or not a.tmux:
        print("claude and tmux must be on PATH (or pass --claude / --tmux)", file=sys.stderr)
        return 2
    sdir = Path(
        os.environ.get("HUB_SESSION_DIR") or Path.home() / ".local/state/agent-hub/sessions"
    )
    dbp = os.environ.get("HUB_DB_PATH")
    ops = RealOps(a.url, token, cwd=Path(a.cwd), claude=a.claude, tmux=a.tmux, session_dir=sdir,
                  db_path=Path(dbp) if dbp else None)  # fmt: skip
    try:
        me = ops.whoami(a.me)
        print(f"as {me}; close mode {a.close}; waiting up to {a.timeout_s:.0f}s for the reply "
              f"(the demo first waits ~{QUIET_S:.0f}s after the close so the hub rings the wake)", flush=True)  # fmt: skip
        d = run_demo(ops, close_mode=a.close, timeout_s=a.timeout_s, keep=a.keep)
    except SetupError as e:
        print(f"setup error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 2
    print(render(d))
    return 0 if d.verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())

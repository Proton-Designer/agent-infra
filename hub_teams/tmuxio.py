"""tmux access for the launcher and the supervisor (one class, so tests drive a real scratch tmux or a fake).

Targets are `=<session>:=<window>`: each `=` makes that name an EXACT match (a bare `team-a` would prefix-match `team-ab`, and the
window `engineer-1` of a gone member would hit `engineer-10`).
Only argv lists are executed (no shell); text goes into a pane only through hub_teams.typeonce.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from hub_teams import typeonce

SESSION_RE = re.compile(r"^team-[a-z][a-z0-9-]{1,38}[a-z0-9]$|^[A-Za-z0-9_-]{1,60}$")
WINDOW_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SHELLS = ("", "bash", "zsh", "sh", "-bash", "-zsh", "fish")


SERVERS_FILE = "servers.json"  # in the state folder: {session: server name}; a session not in it is on the default server


class Tmux:
    """A team created with a server of its own (`-L <name>`) is asked and typed into there; every other session on the default
    server. Which is which is this host's own file, written when a team is created and never taken from the hub."""

    def __init__(self, binary: str = "tmux", sleep=time.sleep, servers: Path | None = None):
        self.bin, self.sleep, self.servers = binary, sleep, servers
        self.damaged = False  # the file of servers was last read from its good copy

    def labels(self) -> dict[str, str]:
        """{session: server name}. A file that cannot be read, or is gone, is answered from the last good copy (`damaged` says
        so): an own-server team must never be looked for on the default server, where its members would be started again.
        With no copy either, it raises: not to be guessed."""
        if self.servers is None:
            return {}
        good = self.servers.with_name(self.servers.name + ".good")
        try:
            got = self._names(self.servers)
        except (OSError, ValueError) as e:
            if isinstance(e, FileNotFoundError) and not good.exists():
                return {}  # never written: every session is on the default server
            got = self._names(good)
            self.damaged = True
            return got
        self.damaged = False
        return got

    @staticmethod
    def _names(path: Path) -> dict[str, str]:
        got = json.loads(path.read_text())
        if not isinstance(got, dict):
            raise ValueError(f"{path.name} is not a table of sessions")
        return {
            s: n
            for s, n in got.items()
            if SESSION_RE.fullmatch(s) and isinstance(n, str) and SESSION_RE.fullmatch(n)
        }

    def label(self, session: str) -> str:
        return self.labels().get(session, "")

    def at(self, session: str) -> list[str]:
        """The options that make a tmux command go to the server of that session."""
        name = self.label(session)
        return ["-L", name] if name else []

    def own_server(self, session: str, own: bool) -> None:
        """Decided once, when the team is created here."""
        if self.servers is None:
            return
        got = self.labels()
        if own:
            got[session] = session
        elif got.pop(session, None) is None:
            return
        for path in (self.servers, self.servers.with_name(self.servers.name + ".good")):
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(got))
            tmp.replace(path)

    def _run(self, *a: str, session: str = "") -> subprocess.CompletedProcess[str]:
        server = self.at(session) if session else []
        return subprocess.run([self.bin, *server, *a], capture_output=True, text=True, timeout=20)

    @staticmethod
    def target(session: str, window: str = "") -> str:
        if not SESSION_RE.fullmatch(session) or (window and not WINDOW_RE.fullmatch(window)):
            raise ValueError("bad tmux session/window name")
        return f"={session}:={window}" if window else f"={session}"

    def server(self, name: str = "") -> tuple[int, str] | None:
        """(pid, socket path) of the default server, or the named one, if it answers; None when not (asking starts none)."""
        named = ["-L", name] if name else []
        r = self._run(*named, "display-message", "-p", "#{pid} #{socket_path}")
        pid, _, sock = r.stdout.strip().partition(" ")
        return (int(pid), sock) if r.returncode == 0 and pid.isdigit() and sock else None

    def has_session(self, session: str) -> bool:
        return self._run("has-session", "-t", self.target(session), session=session).returncode == 0

    def windows(self, session: str) -> list[str]:
        r = self._run(
            "list-windows", "-t", self.target(session), "-F", "#{window_name}", session=session
        )
        return r.stdout.split() if r.returncode == 0 else []

    def new_session(self, session: str, window: str, cwd: str, cmd: str) -> bool:
        if not SESSION_RE.fullmatch(session) or not WINDOW_RE.fullmatch(window):
            raise ValueError("bad tmux session/window name")
        return (
            self._run(
                "new-session", "-d", "-s", session, "-n", window, "-c", cwd, cmd, session=session
            ).returncode
            == 0
        )

    def new_window(self, session: str, window: str, cwd: str, cmd: str) -> bool:
        if not WINDOW_RE.fullmatch(window):
            raise ValueError("bad tmux window name")
        return (
            self._run(
                "new-window",
                "-d",
                "-t",
                self.target(session),
                "-n",
                window,
                "-c",
                cwd,
                cmd,
                session=session,
            ).returncode
            == 0
        )

    def kill_window(self, session: str, window: str) -> None:
        self._run("kill-window", "-t", self.target(session, window), session=session)

    def kill_session(self, session: str) -> None:
        self._run("kill-session", "-t", self.target(session), session=session)

    def pane(self, session: str, window: str, lines: int = 60) -> str:
        r = self._run(
            "capture-pane",
            "-p",
            "-t",
            self.target(session, window),
            "-S",
            f"-{lines}",
            session=session,
        )
        return r.stdout if r.returncode == 0 else ""

    def pane_command(self, session: str, window: str) -> str:
        r = self._run(
            "display-message",
            "-p",
            "-t",
            self.target(session, window),
            "#{pane_current_command}",
            session=session,
        )
        return r.stdout.strip() if r.returncode == 0 else ""

    def pane_styled(self, session: str, window: str, lines: int = 40) -> str:
        """Like `pane`, with the colour/attribute escapes (to tell faint placeholder text from typed text)."""
        r = self._run(
            "capture-pane",
            "-e",
            "-p",
            "-t",
            self.target(session, window),
            "-S",
            f"-{lines}",
            session=session,
        )
        return r.stdout if r.returncode == 0 else ""

    def pane_id(self, session: str, window: str) -> str:
        """`%N` of the window's active pane ("" when there is none)."""
        r = self._run(
            "display-message",
            "-p",
            "-t",
            self.target(session, window),
            "#{pane_id}",
            session=session,
        )
        out = r.stdout.strip() if r.returncode == 0 else ""
        return out if out.startswith("%") else ""

    def pane_pid(self, session: str, window: str) -> int | None:
        r = self._run(
            "display-message",
            "-p",
            "-t",
            self.target(session, window),
            "#{pane_pid}",
            session=session,
        )
        out = r.stdout.strip() if r.returncode == 0 else ""
        return int(out) if out.isdigit() else None

    def type(
        self,
        session: str,
        window: str,
        text: str,
        *,
        login_live: bool | None = None,
        allow_busy: bool = False,
    ) -> str:
        """Type and submit `text`, only into an empty box nobody is at (typeonce). "" when it went, else why it did not."""
        return typeonce.type_once(
            self.target(session, window),
            text,
            tmux=self.bin,
            server=self.at(session),
            login_live=login_live,
            allow_busy=allow_busy,
        )

    def session_pane(self, session: str, lines: int = 60, styled: bool = False) -> str:
        """The active pane of a single-window session (the librarian), whatever its window is called."""
        keep = ["-e"] if styled else []
        r = self._run("capture-pane", *keep, "-p", "-t", self.target(session) + ":", "-S", f"-{lines}", session=session)  # fmt: skip
        return r.stdout if r.returncode == 0 else ""

    def session_type(self, session: str, text: str) -> str:
        return typeonce.type_once(
            self.target(session) + ":", text, tmux=self.bin, server=self.at(session)
        )

    def key(self, session: str, window: str, k: str) -> None:
        self._run("send-keys", "-t", self.target(session, window), k, session=session)

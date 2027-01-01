"""tmux access for the launcher and the supervisor (one class, so tests drive a real scratch tmux or a fake).

Targets are `=<session>:=<window>`: each `=` makes that name an EXACT match (a bare `team-a` would prefix-match `team-ab`, and the
window `engineer-1` of a gone member would hit `engineer-10`).
Only argv lists are executed (no shell); text goes into a pane only through hub_teams.typeonce.
"""

from __future__ import annotations

import re
import subprocess
import time

from hub_teams import typeonce

SESSION_RE = re.compile(r"^team-[a-z][a-z0-9-]{1,38}[a-z0-9]$|^[A-Za-z0-9_-]{1,60}$")
WINDOW_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SHELLS = ("", "bash", "zsh", "sh", "-bash", "-zsh", "fish")


class Tmux:
    def __init__(self, binary: str = "tmux", sleep=time.sleep):
        self.bin, self.sleep = binary, sleep

    def _run(self, *a: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self.bin, *a], capture_output=True, text=True, timeout=20)

    @staticmethod
    def target(session: str, window: str = "") -> str:
        if not SESSION_RE.fullmatch(session) or (window and not WINDOW_RE.fullmatch(window)):
            raise ValueError("bad tmux session/window name")
        return f"={session}:={window}" if window else f"={session}"

    def server(self) -> tuple[int, str] | None:
        """(pid, socket path) of the server that answers; None when none does (asking starts none)."""
        r = self._run("display-message", "-p", "#{pid} #{socket_path}")
        pid, _, sock = r.stdout.strip().partition(" ")
        return (int(pid), sock) if r.returncode == 0 and pid.isdigit() and sock else None

    def has_session(self, session: str) -> bool:
        return self._run("has-session", "-t", self.target(session)).returncode == 0

    def windows(self, session: str) -> list[str]:
        r = self._run("list-windows", "-t", self.target(session), "-F", "#{window_name}")
        return r.stdout.split() if r.returncode == 0 else []

    def new_session(self, session: str, window: str, cwd: str, cmd: str) -> bool:
        if not SESSION_RE.fullmatch(session) or not WINDOW_RE.fullmatch(window):
            raise ValueError("bad tmux session/window name")
        return (
            self._run("new-session", "-d", "-s", session, "-n", window, "-c", cwd, cmd).returncode
            == 0
        )

    def new_window(self, session: str, window: str, cwd: str, cmd: str) -> bool:
        if not WINDOW_RE.fullmatch(window):
            raise ValueError("bad tmux window name")
        return (
            self._run(
                "new-window", "-d", "-t", self.target(session), "-n", window, "-c", cwd, cmd
            ).returncode
            == 0
        )

    def kill_window(self, session: str, window: str) -> None:
        self._run("kill-window", "-t", self.target(session, window))

    def kill_session(self, session: str) -> None:
        self._run("kill-session", "-t", self.target(session))

    def pane(self, session: str, window: str, lines: int = 60) -> str:
        r = self._run("capture-pane", "-p", "-t", self.target(session, window), "-S", f"-{lines}")
        return r.stdout if r.returncode == 0 else ""

    def pane_command(self, session: str, window: str) -> str:
        r = self._run(
            "display-message", "-p", "-t", self.target(session, window), "#{pane_current_command}"
        )
        return r.stdout.strip() if r.returncode == 0 else ""

    def pane_styled(self, session: str, window: str, lines: int = 40) -> str:
        """Like `pane`, with the colour/attribute escapes (to tell faint placeholder text from typed text)."""
        r = self._run(
            "capture-pane", "-e", "-p", "-t", self.target(session, window), "-S", f"-{lines}"
        )
        return r.stdout if r.returncode == 0 else ""

    def pane_id(self, session: str, window: str) -> str:
        """`%N` of the window's active pane ("" when there is none)."""
        r = self._run("display-message", "-p", "-t", self.target(session, window), "#{pane_id}")
        out = r.stdout.strip() if r.returncode == 0 else ""
        return out if out.startswith("%") else ""

    def pane_pid(self, session: str, window: str) -> int | None:
        r = self._run("display-message", "-p", "-t", self.target(session, window), "#{pane_pid}")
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
            login_live=login_live,
            allow_busy=allow_busy,
        )

    def session_pane(self, session: str, lines: int = 60, styled: bool = False) -> str:
        """The active pane of a single-window session (the librarian), whatever its window is called."""
        keep = ["-e"] if styled else []
        r = self._run("capture-pane", *keep, "-p", "-t", self.target(session) + ":", "-S", f"-{lines}")  # fmt: skip
        return r.stdout if r.returncode == 0 else ""

    def session_type(self, session: str, text: str) -> str:
        return typeonce.type_once(self.target(session) + ":", text, tmux=self.bin)

    def key(self, session: str, window: str, k: str) -> None:
        self._run("send-keys", "-t", self.target(session, window), k)

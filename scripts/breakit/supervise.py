"""The copy's team supervisor: the real loop of `hub_teams supervise`, with three differences. Member tokens are files in the
drill's folder (the launcher's own `token_cmd`, made for scratch runs), so the Keychain is not used at all. It opens no terminal
window. It starts no sweep or guard thread, because those act on the whole machine. Only the drill runs this.

The file `state/main-stuck` stops the main loop where it stands, as a tmux call that never returns would (the other threads go
on); DRILL_NO_BEATS leaves no sign of life. DRILL_REFRESH_MB is the size from which a stand-in counts as grown; with
DRILL_NEW_SESSION a member that is started again gets a new conversation (planted)."""

from __future__ import annotations

import os
import shlex
import sys
import threading
import time
import uuid
from dataclasses import replace
from functools import partial
from pathlib import Path

from hub_teams import __main__ as entry
from hub_teams import registry, runtime, signin_restart, supervisor, tailnet_key, window
from hub_teams.resources import refresh
from hub_teams.supervisor import DISK_EVERY_S, SERVICE, TeamSupervisor
from ops import beats


class Files:
    """The supervisor's secret store, as files only this account can read."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    def get(self, agent_id: str) -> str | None:
        try:
            return (self.folder / agent_id).read_text() or None
        except OSError:
            return None

    def set(self, agent_id: str, token: str) -> None:
        with open(
            os.open(self.folder / agent_id, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
        ) as f:
            f.write(token)

    def delete(self, agent_id: str) -> None:
        (self.folder / agent_id).unlink(missing_ok=True)


def _signins(sup: TeamSupervisor) -> None:
    """The live one's two threads for the logins, at its own pace. The librarian and Jarvis are no part of the copy: the code that
    would start them again after a sign-in is taken out, so that it cannot reach the live ones."""
    signin_restart._librarian = lambda *_: None
    signin_restart._jarvis = lambda *_: None
    if os.environ.get("DRILL_NO_RETURN"):  # the row planted-nobody-brought-back
        signin_restart.restart = lambda *_: ([], [], None)
    sup.start_signins()

    def looks() -> None:
        while True:
            try:
                sup.check_signins(sup.clock())
            except Exception as e:  # noqa: BLE001  tried again next time
                sup.log("signin_check_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
            time.sleep(DISK_EVERY_S)

    threading.Thread(target=looks, daemon=True, name="signin-looks").start()


def main() -> int:
    window.show = lambda *_: None  # no terminal window for the copy's teams
    lock = entry.only_one(registry.state_dir())
    if lock is None:
        print("team-supervisor: another one runs on this state folder", file=sys.stderr)
        return 1
    if not os.environ.get("DRILL_NO_BEATS"):
        beats.start(SERVICE, ["main", "members", "machine"])  # the threads that run here
    stuck = registry.state_dir().parent / "main-stuck"
    tokens = Path(os.environ["DRILL_TOKENS"])
    sup = runtime.build(store=Files(tokens))
    sup.launcher.token_cmd = f"cat {shlex.quote(str(tokens))}/{{agent}}"
    if grown := os.environ.get("DRILL_REFRESH_MB"):
        refresh.SESSION_BYTES = int(grown) * refresh.MB
    if os.environ.get("DRILL_NEW_SESSION"):
        start = sup.launcher.start_member
        sup.launcher.start_member = lambda spec, m: start(spec, replace(m, session_id=str(uuid.uuid4())))  # type: ignore[method-assign]  # fmt: skip
    sup.start_heartbeat()
    sup.start_machine_reports()
    if os.environ.get("DRILL_SIGNINS"):
        _signins(sup)
    if count := os.environ.get("DRILL_CRASHLOOP_N"):  # the row planted-no-crashloop
        supervisor.CRASHLOOP_N = int(count)
    tool = os.environ.get(
        "DRILL_TAILSCALE"
    )  # the row key-ends: a tailscale that says the date it is given
    if tool:
        tailnet_key.read = partial(tailnet_key.read, Path(tool).parent / "ts.sock", tool)
    while True:
        while stuck.exists():
            stuck.unlink()  # the one that starts after this one is not stuck
            time.sleep(10**6)
        try:
            if tool:  # the live one looks from its guard thread, which the copy does not start
                sup.check_tailnet_key(time.time())
            sup.tick()
        except Exception as e:  # noqa: BLE001  as in hub_teams: the supervisor itself never dies
            sup.log("tick_error", error=f"{type(e).__name__}: {str(e)[:120]}")
        sup.await_runs(2.0, 1.0)


if __name__ == "__main__":
    sys.exit(main())

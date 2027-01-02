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
import time
import uuid
from dataclasses import replace
from pathlib import Path

from hub_teams import __main__ as entry
from hub_teams import registry, runtime, window
from hub_teams.resources import refresh
from hub_teams.supervisor import SERVICE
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
    while True:
        while stuck.exists():
            stuck.unlink()  # the one that starts after this one is not stuck
            time.sleep(10**6)
        try:
            sup.tick()
        except Exception as e:  # noqa: BLE001  as in hub_teams: the supervisor itself never dies
            sup.log("tick_error", error=f"{type(e).__name__}: {str(e)[:120]}")
        sup.await_runs(2.0, 1.0)


if __name__ == "__main__":
    sys.exit(main())

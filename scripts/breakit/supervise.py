"""The copy's team supervisor: the real loop of `hub_teams supervise`, with three differences. Member tokens are files in the
drill's folder (the launcher's own `token_cmd`, made for scratch runs), so the Keychain is not used at all. It opens no terminal
window. It starts no sweep or guard thread, because those act on the whole machine. Only the drill runs this."""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from hub_teams import runtime, window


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


def main() -> None:
    window.show = lambda *_: None  # no terminal window for the copy's teams
    tokens = Path(os.environ["DRILL_TOKENS"])
    sup = runtime.build(store=Files(tokens))
    sup.launcher.token_cmd = f"cat {shlex.quote(str(tokens))}/{{agent}}"
    sup.start_heartbeat()
    sup.start_machine_reports()
    while True:
        try:
            sup.tick()
        except Exception as e:  # noqa: BLE001  as in hub_teams: the supervisor itself never dies
            sup.log("tick_error", error=f"{type(e).__name__}: {str(e)[:120]}")
        sup.await_runs(2.0, 1.0)


if __name__ == "__main__":
    main()

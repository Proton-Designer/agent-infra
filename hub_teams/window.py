"""TEAM-ACCOUNT: a terminal window on this Mac that shows a team just started. Ghostty for the first Claude account, Apple's
Terminal for any other, as Ayman uses them. The team itself runs in tmux: closing the window stops nothing, and a window that
cannot be opened never fails a start."""

from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from hub_teams import accounts
from hub_teams.spec import TeamSpec

log = logging.getLogger("hub_teams.window")
OPEN = "/usr/bin/open"


def _run(argv: list[str]) -> bool:
    try:
        return subprocess.run(argv, capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def watched(tmux: str, session: str, server: Sequence[str] = ()) -> bool:
    """Somebody already has this team open."""
    try:
        r = subprocess.run(
            [tmux, *server, "list-clients", "-t", f"={session}", "-F", "#{client_tty}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and bool(r.stdout.strip())


def ghostty(tmux: str, session: str, server: Sequence[str] = ()) -> list[str]:
    # never -g (behind other apps): Ghostty makes its first window only once it comes to the front (tried on the Mini)
    return [OPEN, "-na", "Ghostty.app", "--args", "--window-save-state=never",
            "--quit-after-last-window-closed=true", "-e", tmux, *server, "attach", "-t", f"={session}"]  # fmt: skip


def terminal(tmux: str, session: str, team_dir: Path, server: Sequence[str] = ()) -> list[str]:
    """Terminal runs a .command file it is asked to open: no permission to control the app is needed."""
    f = team_dir / "bin" / "open.command"
    argv = [tmux, *server, "attach", "-t", "=" + session]
    f.write_text(f"#!/bin/bash\nexec {shlex.join(argv)}\n")
    f.chmod(0o755)
    return [OPEN, "-g", "-a", "Terminal", str(f)]


def show(spec: TeamSpec, server: Sequence[str] = ()) -> None:
    """`server`: the options that name the tmux server the team runs in."""
    tmux, session = shutil.which("tmux"), spec.tmux_session
    if not tmux or watched(tmux, session, server):
        return
    try:
        first = spec.policies.claude_account == accounts.MAIN
        if first and _run(ghostty(tmux, session, server)):
            return
        if not _run(terminal(tmux, session, spec.team_dir, server)):
            log.warning("no terminal window opened for %s", session)
    except OSError as e:
        log.warning("no terminal window opened for %s: %s", session, type(e).__name__)

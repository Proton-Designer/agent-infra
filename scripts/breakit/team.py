"""One team on the copy: the copy's supervisor under launchd, a `claude` that only sits in its window, its own tmux server."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

from scripts.breakit import copy, guard

HOST = "mini"  # the copy's hub tells a silent always-on machine apart by this name
TEAM = "drillteam"
SCOPES = "hub:read,hub:send,hub:teams,hub:directives,hub:provision"
CLAUDE = """#!/bin/bash
# stands in for claude: what its window shows is a file, so a row can make it show a screen
f="${0%/*}/screen-${AGENT_TEAM_AGENT:-none}"
printf 'stand-in for claude\\n\\n\u276f \\n  ? for shortcuts\\n' > "$f"
exec /usr/bin/tail -n +1 -F "$f"
"""


def socket_of(root: Path) -> Path:
    """The copy's tmux socket: where its supervisor and hub-node find it too (TMUX_TMPDIR/tmux-<uid>/default)."""
    return root / "tmux" / f"tmux-{os.getuid()}" / "default"


def tmux(c: copy.Copy, *args: str) -> subprocess.CompletedProcess[str]:
    """Always by the socket's own path: by TMUX_TMPDIR alone, a folder that is gone would mean the LIVE server."""
    path = guard.inside(socket_of(c.root), c.root)
    if not path.parent.is_dir():
        raise guard.Refused(f"the copy's tmux folder is missing: {path.parent}")
    argv = ["tmux", "-S", str(path), *args]
    return subprocess.run(
        argv, env=c.env(), cwd=c.root, capture_output=True, text=True, timeout=20, check=False
    )


def windows(c: copy.Copy) -> dict[str, int]:
    """{window name: pid of what runs in it}, of the copy's own tmux server."""
    out = tmux(c, "list-panes", "-a", "-F", "#{window_name} #{pane_pid} #{pane_dead}").stdout
    rows = (line.split() for line in out.splitlines())
    return {name: int(pid) for name, pid, dead in rows if dead == "0"}


def server_pid(c: copy.Copy) -> int | None:
    got = tmux(c, "display-message", "-p", "#{pid}")
    return int(got.stdout) if got.returncode == 0 and got.stdout.strip() else None


def supervisor_env(c: copy.Copy, **more: str) -> dict[str, str]:
    claude = c.root / "bin" / "claude"
    claude.write_text(CLAUDE)
    claude.chmod(0o755)
    return c.env(
        HUB_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
        HUB_MACHINE=HOST,
        TEAM_CLAUDE=str(claude),
        TEAM_PROVISIONER_TOKEN=c.tokens["provisioner"],
        DRILL_TOKENS=str(c.data / "member-tokens"),
        HUB_TMUX_REPAIR="on",  # phase 10: a lost socket file is asked for again
        **more,
    )


def start_supervisor(c: copy.Copy, **more: str) -> None:
    c.start_job(
        "team-supervisor",
        [sys.executable, "-m", "scripts.breakit.supervise"],
        supervisor_env(c, **more),
    )


def _post(c: copy.Copy, path: str, body: dict) -> dict:
    url = guard.url(f"http://127.0.0.1:{copy.HUB_PORT}{path}")
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Authorization": f"Bearer {c.tokens['owner']}", "Content-Type": "application/json"})  # fmt: skip  # noqa: S310
    with urllib.request.urlopen(req, timeout=30) as got:  # noqa: S310
        return json.load(got)


def create(c: copy.Copy, team_id: str, name: str, **more: Any) -> None:
    """Ask the copy's hub for a team of two; its supervisor makes it."""
    home = c.root / "home" / "dev" / team_id  # the hub takes a team home only under ~/dev
    home.parent.mkdir(parents=True, exist_ok=True)
    members = [
        {"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"},
        {
            "key": "e1",
            "role_title": "Engineer",
            "role_key": "engineer",
            "model": "sonnet",
            "parent_key": "lead",
        },
    ]
    _post(
        c,
        "/v1/teams",
        {
            "id": team_id,
            "name": name,
            "color": "violet",
            "host": HOST,
            "home_dir": str(home),
            "members": members,
            **more,
        },
    )


def run_states(c: copy.Copy, team_id: str) -> list[tuple[str, str]]:
    """The (step, state) rows of the team's provisioning, oldest first."""
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(
            "SELECT step, state FROM provision_runs WHERE team_id=? ORDER BY at", (team_id,)
        ).fetchall()
    finally:
        con.close()


def supervisor(c: copy.Copy) -> None:
    if "provisioner" not in c.tokens:
        c.make_token("provisioner", "agent", "create", "team-provisioner", "--kind", "claude_code", "--tier", "local", "--machine", HOST, "--scopes", SCOPES)  # fmt: skip
    if not c.loaded("team-supervisor"):
        start_supervisor(c)


def ensure(c: copy.Copy) -> None:
    """The team runs: made once per copy, its provisioning finished, both members each in its window."""
    supervisor(c)
    if not run_states(c, TEAM):
        create(c, TEAM, "Drill team")
    ends = {("_run", "succeeded"), ("_run", "failed")}
    if copy.wait_for(lambda: bool(ends & set(run_states(c, TEAM))), 360, 3) is None or (
        "_run",
        "succeeded",
    ) not in run_states(c, TEAM):
        raise RuntimeError(f"the copy's team was not provisioned: {run_states(c, TEAM)[-3:]}")
    if copy.wait_for(lambda: len(windows(c)) >= 2, 180, 2) is None:
        raise RuntimeError(f"the copy's team did not come up: windows {list(windows(c))}")
    if pid := server_pid(c):
        c.ledger.process(pid, "tmux server")
    c.note_family("team-supervisor")


def on_own_server(c: copy.Copy, sock: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """A team's own server of the copy, by its socket's own path."""
    argv = ["tmux", "-S", str(guard.inside(sock, c.root)), *args]
    return subprocess.run(
        argv, env=c.env(), cwd=c.root, capture_output=True, text=True, timeout=20, check=False
    )


def end_own_servers(c: copy.Copy) -> None:
    for sock in socket_of(c.root).parent.glob("*"):
        if sock.name != "default":
            on_own_server(c, sock, "kill-server")


def end(c: copy.Copy) -> None:
    """The copy's tmux server (it outlives the supervisor's job)."""
    end_own_servers(c)
    if (c.root / "bin" / "claude").exists() and socket_of(c.root).exists():
        tmux(c, "kill-server")

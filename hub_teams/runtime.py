"""Wiring from the environment: the hub URL, the `team-provisioner` token (Keychain item agent-hub-team, account team-provisioner), the
host name, the registry and tmux. Used by the CLI (`python -m hub_teams`) and by the hub-node `team_launch` action."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from hub_teams import launcher, window
from hub_teams.api import PROVISIONER_ID, HttpHubApi
from hub_teams.provision import Provisioner
from hub_teams.registry import Registry
from hub_teams.secrets import KeychainStore, SecretStore
from hub_teams.supervisor import TeamSupervisor, default_usage_file
from hub_teams.tmuxio import SERVERS_FILE, Tmux


def build(
    host: str | None = None, store: SecretStore | None = None, hub_url: str | None = None
) -> TeamSupervisor:
    host = host or os.environ.get("HUB_MACHINE") or "mini"
    hub_url = hub_url or os.environ.get("HUB_URL") or "http://127.0.0.1:8700"
    store = store or KeychainStore()
    token = os.environ.get("TEAM_PROVISIONER_TOKEN") or store.get(PROVISIONER_ID)
    if not token:
        raise RuntimeError(
            f"no {PROVISIONER_ID} token (Keychain item agent-hub-team, account {PROVISIONER_ID}); see docs/runbooks/agent-teams-host.md"
        )
    api = HttpHubApi(hub_url, token)
    reg = Registry()
    tmux = Tmux(servers=reg.base / SERVERS_FILE)
    la = launcher.TeamLauncher(
        tmux, hub_url, launcher.repo_root(), os.environ.get("TEAM_CLAUDE", "claude")
    )
    la.show = lambda spec: window.show(spec, tmux.at(spec.tmux_session))
    prov = Provisioner(
        api,
        store,
        la,
        reg,
        hub_url,
        claimer=f"team-supervisor@{host}",
        log=lambda s: _log("provision", {"msg": s}),
    )
    return TeamSupervisor(host, api, reg, la, prov, tmux, default_usage_file(), log=_log)


def _log(event: str, kw: dict) -> None:
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event, **kw}
    print(json.dumps(row), file=sys.stdout, flush=True)
    d = Path(os.environ.get("TEAMS_STATE_DIR") or "~/.local/state/agent-teams").expanduser()
    try:
        d.mkdir(parents=True, exist_ok=True)
        with (d / "supervisor.log").open("a") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass

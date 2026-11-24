#!/usr/bin/env python3
"""LIVE smoke for the team engine (TASK-151): ONE real 2-member team (lead sonnet + engineer haiku) in ~/dev/scratch-team on THIS machine.

What is real: tmux, claude (two sessions), the hub identities (created with the admin CLI `scripts/prod.sh hub agent create`, revoked at
teardown), the Keychain items (agent-hub-team, deleted at teardown), the SessionStart hook, the forbidden-ops gate, the kickoff DM over the
real hub. What is faked: the hub's teams API (docs/80-agent-teams-api.md is not on the production hub until TASK-150 merges): runs, steps,
member state are recorded in memory and printed.

    uv run python scripts/teams-live-smoke.py --yes [--keep]        (--keep leaves it running; the default tears everything down)
Prints one JSON line per check. Exit 0 only if every check passed and the teardown left nothing behind.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from hub_teams import launcher  # noqa: E402
from hub_teams.provision import Provisioner  # noqa: E402
from hub_teams.registry import Registry  # noqa: E402
from hub_teams.secrets import KeychainStore  # noqa: E402
from hub_teams.supervisor import TeamSupervisor  # noqa: E402
from hub_teams.tmuxio import Tmux  # noqa: E402
from tests.hub_teams.fakes import FakeHub, hub_payload  # noqa: E402

SLUG = "scratch-team"
HOME = Path.home() / "dev" / "scratch-team"
HUB = "http://127.0.0.1:8700"
RESULTS: list[tuple[str, bool]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok))
    print(json.dumps({"check": name, "ok": ok, "detail": detail[:300]}), flush=True)


def prod(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(REPO / "scripts" / "prod.sh"), "hub", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


class LiveHub(FakeHub):
    """FakeHub, except identities are real hub agents and the kickoff DM really goes over the hub."""

    def __init__(self) -> None:
        super().__init__()
        self.sender_token = ""

    def create_agent(self, agent_id, kind, scopes, display_name, machine):
        r = prod(
            "agent",
            "create",
            agent_id,
            "--kind",
            kind,
            "--tier",
            "local",
            "--machine",
            machine,
            "--scopes",
            ",".join(s for s in scopes if s != "hub:directives"),
        )
        m = re.search(r"ahk_[A-Za-z0-9_-]+", r.stdout)
        if r.returncode != 0 or not m:
            raise RuntimeError(f"agent create failed for {agent_id}: exit {r.returncode}")
        self.agents[agent_id] = list(scopes)
        return m.group(0)  # goes straight to the Keychain through the provisioner; never printed

    def send_dm(self, to_agent, text, data=None):
        req = urllib.request.Request(
            f"{HUB}/v1/dm/{to_agent}/messages",
            data=json.dumps({"body": text, "data": data or {}}).encode(),
            headers={
                "Authorization": f"Bearer {self.sender_token}",
                "Content-Type": "application/json",
            },
        )
        urllib.request.urlopen(req, timeout=10).read()
        self.dms.append((to_agent, text, data or {}))


def teardown(
    hub: LiveHub, tmux: Tmux, store: KeychainStore, reg: Registry, agents: list[str]
) -> bool:
    tmux.kill_session(f"team-{SLUG}")
    clean = True
    for a in agents:
        r = prod("agent", "revoke", a)
        clean &= r.returncode == 0
        subprocess.run(
            ["security", "delete-generic-password", "-s", "agent-hub-team", "-a", a],
            capture_output=True,
        )
        clean &= store.get(a) is None
    reg.remove(SLUG)
    if HOME.exists() and HOME.name == "scratch-team" and HOME.parent == Path.home() / "dev":
        shutil.rmtree(HOME)
    clean &= not HOME.exists() and not tmux.has_session(f"team-{SLUG}")
    return clean


def main() -> int:
    if "--yes" not in sys.argv:
        print(__doc__)
        return 2
    keep = "--keep" in sys.argv
    if HOME.exists():
        print(
            f"{HOME} already exists; remove it first (this script only ever deletes a directory it created)",
            file=sys.stderr,
        )
        return 2
    state = Path(
        os.environ.get("TEAMS_STATE_DIR") or Path.home() / ".local/state/agent-teams-smoke"
    )
    reg = Registry(state, roots=(Path.home() / "dev",))
    hub, tmux, store = LiveHub(), Tmux(), KeychainStore()
    members = [
        {
            "agent_id": f"{SLUG}-lead-1",
            "role_title": "Team lead",
            "role_key": "lead",
            "parent_agent_id": None,
            "model": "sonnet",
            "effort": None,
            "position": 0,
        },
        {
            "agent_id": f"{SLUG}-engineer-1",
            "role_title": "Engineer",
            "role_key": "engineer",
            "parent_agent_id": f"{SLUG}-lead-1",
            "model": "haiku",
            "effort": "low",
            "position": 1,
        },
    ]
    lead, eng = (m["agent_id"] for m in members)
    sender = f"{SLUG}-kickoff"
    agents = [lead, eng, sender]
    # a temporary sender identity for the kickoff DM (the real engine DMs as team-provisioner)
    r = prod(
        "agent",
        "create",
        sender,
        "--kind",
        "claude_code",
        "--tier",
        "local",
        "--machine",
        "mini",
        "--scopes",
        "hub:read,hub:send",
    )
    m = re.search(r"ahk_[A-Za-z0-9_-]+", r.stdout)
    check("temporary kickoff sender created", r.returncode == 0 and bool(m))
    if not m:
        return 1
    hub.sender_token = m.group(0)
    la = launcher.TeamLauncher(tmux, HUB, REPO, "claude", settle_timeout=120)
    prov = Provisioner(hub, store, la, reg, HUB, roots=(Path.home() / "dev",))
    now = [time.time()]
    events: list[tuple[str, dict]] = []
    sup = TeamSupervisor(
        "mini",
        hub,
        reg,
        la,
        prov,
        tmux,
        Path.home() / ".claude" / "usage-state.json",
        None,
        (Path.home() / "dev",),
        clock=lambda: now[0],
        log=lambda e, k: events.append((e, k)),
    )
    ok_all = False
    try:
        hub.payloads["SMOKE1"] = hub_payload(SLUG, str(HOME), "SMOKE1", members=members)
        t0 = time.time()
        out = prov.create("SMOKE1", hub.payloads["SMOKE1"])
        check(
            "provision (7 steps)",
            out.ok,
            f"{out.failed_step}: {out.detail} in {time.time() - t0:.1f}s",
        )
        steps = [(s, st) for (_, s, st, _) in hub.steps if st == "ok"]
        check(
            "every step reported ok",
            [s for s, _ in steps]
            == [
                "validate",
                "identities",
                "charter",
                "grounding",
                "launch",
                "kickoff",
                "supervisor",
            ],
            str(steps),
        )
        spec = reg.load(SLUG)[0]  # type: ignore[index]
        check(
            "tmux session with a window per member",
            sorted(tmux.windows(spec.tmux_session)) == ["engineer-1", "lead-0"],
            str(tmux.windows(spec.tmux_session)),
        )
        check(
            "members run the right models",
            all(
                f"--model {m.model}" in (launcher.member_dir(spec, m) / "launch.sh").read_text()
                for m in spec.members
            ),
        )
        # the real claude sessions load their grounding through the SessionStart hook (fixed session ids make the transcripts findable)
        deadline = time.time() + 90
        seen: dict[str, bool] = {}
        while time.time() < deadline and len(seen) < 2:
            for mem in spec.members:
                tr = launcher.transcript_for(mem.session_id)
                if (
                    tr
                    and "TEAM SESSION (startup)" in tr.read_text(errors="ignore")
                    and mem.agent_id in tr.read_text(errors="ignore")
                ):
                    seen[mem.agent_id] = True
            time.sleep(2)
        check(
            "SessionStart grounding reached both real sessions (transcripts by fixed session id)",
            len(seen) == 2,
            str(sorted(seen)),
        )
        # the lead acts on the real kickoff DM (Channels push); give it a minute
        time.sleep(45)
        ltr = launcher.transcript_for(spec.lead.session_id)
        text = ltr.read_text(errors="ignore") if ltr else ""
        check(
            "lead received the kickoff over the hub",
            "team_kickoff" in text or "Kickoff for team" in text,
            f"transcript {'found' if ltr else 'missing'}",
        )
        # supervisor tick: real ctx % from the real transcripts, reported like the console would receive it
        now[0] = time.time()
        sup.tick()
        rep = hub.states[-1][2] if hub.states else []
        check(
            "member-state report has real ctx % and idle/busy",
            len(rep) == 2
            and all(r["ctx_pct"] is not None and r["state"] in ("idle", "busy") for r in rep),
            json.dumps(rep),
        )
        # kill the engineer: the supervisor restarts it (same session, --resume)
        tmux.kill_window(spec.tmux_session, spec.member(eng).window)
        check("engineer is down after the kill", not la.member_alive(spec, spec.member(eng)))
        now[0] += 10
        sup.tick()
        check(
            "supervisor restarted the engineer",
            la.member_alive(spec, spec.member(eng))
            and any(e == "member_restart" for e, _ in events),
            str([e for e, _ in events]),
        )
        sh = (launcher.member_dir(spec, spec.member(eng)) / "launch.sh").read_text()
        check(
            "engineer launch resumes its fixed session id",
            "--resume" in sh and spec.member(eng).session_id in sh,
        )
        # a dangerous command is stopped by the forbidden-ops gate even in bypass mode
        gate = subprocess.run(
            ["bash", str(spec.team_dir / "bin" / "forbidden-ops-gate.sh")],
            input=json.dumps({"tool_input": {"command": "git push --force origin main"}}),
            capture_output=True,
            text=True,
        )
        check("forbidden-ops gate denies a force push", "deny" in gate.stdout.lower())
        ok_all = all(ok for _, ok in RESULTS)
    finally:
        if keep and ok_all:
            print(
                "--keep: leaving the team running (agents, Keychain items, tmux session, ~/dev/scratch-team)"
            )
        else:
            clean = teardown(hub, tmux, store, reg, agents)
            check(
                "teardown left nothing behind (agents revoked, Keychain items, tmux, directory)",
                clean,
            )
    bad = [n for n, ok in RESULTS if not ok]
    print(
        f"\nall {len(RESULTS)} checks passed"
        if not bad
        else f"\n{len(bad)}/{len(RESULTS)} FAILED: {bad}"
    )
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

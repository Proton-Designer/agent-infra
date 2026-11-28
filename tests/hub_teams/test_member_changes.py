# ruff: noqa: F811
"""TEAM-MEMBERS-UI, the host's side, on real tmux with the fake claude: a member added to a team is started (or waits for resume),
one removed is ended and revoked; on an adopted team that holds only for the members added from the console."""

import json
import time

from hub_teams.spec import parse_spec, spec_dict_from_hub
from tests.hub_teams.test_engine import needs_tmux, rig  # noqa: F401


def edit(rig, run_id, members, **team):
    payload = rig.payload(run_id, members=members, action="edit")
    payload["team"].update(team)
    rig.hub.payloads[run_id] = payload
    rig.hub.requested = [{"id": run_id, "action": "edit"}]
    rig.sup.handle_runs()


def joined(rig, base, **kw):
    return {
        "agent_id": f"{rig.slug}-engineer-2", "role_title": "Engineer 2", "role_key": "engineer",
        "parent_agent_id": base[0]["agent_id"], "model": "haiku", "effort": "low", "position": 2, **kw,
    }  # fmt: skip


def up(rig, agent_id):
    spec = rig.spec()
    return rig.launcher.member_alive(spec, spec.member(agent_id))


@needs_tmux
def test_a_member_added_to_a_running_team_starts_and_a_removed_one_is_ended(rig):
    assert rig.provision().ok
    base = rig.payload()["members"]
    new = joined(rig, base)
    edit(rig, "E1", [*base, new])
    aid = new["agent_id"]
    assert aid in rig.hub.agents and rig.store.get(aid) and up(rig, aid)
    md = rig.spec().team_dir / "members" / aid
    assert (md / "mcp.json").exists() and (md / "settings.json").exists()
    window = rig.spec().member(aid).window
    edit(rig, "E2", base)
    assert aid not in rig.hub.agents and rig.store.get(aid) is None
    assert window not in rig.tmux.windows(rig.spec().tmux_session) and up(rig, rig.eng)


@needs_tmux
def test_a_member_added_while_paused_starts_on_resume(rig):
    assert rig.provision().ok
    rig.sup.pause_team(rig.spec(), "manual", 0.0)
    base = rig.payload()["members"]
    new = joined(rig, base)
    edit(rig, "E1", [*base, new])
    assert new["agent_id"] in rig.hub.agents and not up(rig, new["agent_id"])
    rig.sup.resume_team(rig.spec())
    assert up(rig, new["agent_id"])


@needs_tmux
def test_on_an_adopted_team_the_host_runs_only_the_member_added_from_the_console(rig):
    session = f"team-{rig.slug}"  # the Rig fixture kills it
    rig.home.mkdir(parents=True, exist_ok=True)
    assert rig.tmux.new_session(session, "boss", str(rig.home), "sleep 600")
    base = rig.payload()["members"][:1]
    base[0] |= {"tmux_target": f"{session}:boss", "agent_ready": True}
    new = joined(rig, base, managed=True)
    team = {"mode": "adopted", "tmux_session": session}
    edit(rig, "A1", [*base, new], **team)
    aid, lead = new["agent_id"], base[0]["agent_id"]
    assert rig.spec().adopted and up(rig, aid)
    assert set(rig.tmux.windows(session)) == {"boss", aid}  # its own window, beside the team's
    assert (
        aid in rig.hub.agents and lead not in rig.hub.agents
    )  # the team's own identity is never touched
    assert (
        aid
        not in (rig.spec().team_dir / "ADOPTED.md")
        .read_text()
        .split("## Giving")[0]
        .split("|---|---|---|")[1]
        .split("\n\n")[0]
    )
    rig.sup.handle_runs()
    edit(rig, "A2", base, **team)
    assert aid not in rig.hub.agents and rig.tmux.windows(session) == ["boss"]


def test_a_hosted_member_may_not_take_a_window_of_the_team_s_own(tmp_path):
    payload = {
        "team": {"id": "tt1", "name": "T", "home_dir": str(tmp_path / "h"), "host": "mini", "mode": "adopted", "tmux_session": "s"},
        "run": {"id": "R"},
        "members": [
            {"agent_id": "tt1-lead-1", "role_key": "lead", "model": "opus", "tmux_target": "s:tt1-engineer-1"},
            {"agent_id": "tt1-engineer-1", "role_key": "engineer", "model": "sonnet", "managed": True,
             "parent_agent_id": "tt1-lead-1"},
        ],
    }  # fmt: skip
    try:
        parse_spec(spec_dict_from_hub(payload), (tmp_path,))
    except Exception as e:  # noqa: BLE001
        assert "window name" in str(e)
    else:
        raise AssertionError("accepted")


@needs_tmux
def test_a_gone_window_never_stands_for_a_longer_named_one(rig):  # engineer-1 and engineer-10
    session = f"team-{rig.slug}"
    rig.home.mkdir(parents=True, exist_ok=True)
    assert rig.tmux.new_session(session, "keep", str(rig.home), "sleep 600")
    assert rig.tmux.new_window(session, "engineer-10", str(rig.home), "sleep 600")
    rig.tmux.kill_window(session, "engineer-1")
    assert rig.tmux.windows(session) == ["keep", "engineer-10"]
    # reading it gets nothing either (display-message would answer for another pane: callers ask windows() first)
    assert rig.tmux.pane(session, "engineer-1") == ""
    rig.tmux.kill_window(session, "engineer-10")
    assert rig.tmux.windows(session) == ["keep"]


def reading(rig, pct, resets_in):
    window = {"used_percentage": pct, "resets_at": rig.now + resets_in}
    rig.usage.write_text(json.dumps({"captured_at": rig.now, "rate_limits": {"five_hour": window}}))


@needs_tmux
def test_the_usage_pause_covers_a_hosted_member_and_never_the_adopted_team_s_own(rig):
    session = f"team-{rig.slug}"
    rig.home.mkdir(parents=True, exist_ok=True)
    assert rig.tmux.new_session(session, "boss", str(rig.home), "cat")
    base = rig.payload()["members"][:1]
    base[0] |= {"tmux_target": f"{session}:boss", "agent_ready": True}
    new = joined(rig, base, managed=True)
    edit(rig, "A1", [*base, new], mode="adopted", tmux_session=session)
    aid = new["agent_id"]
    assert up(rig, aid)
    pause = rig.home / ".agent-team" / "PAUSE"
    settings = rig.spec().team_dir / "members" / aid / "settings.json"
    assert f"OVERNIGHT_PAUSE_FILE={pause}" in settings.read_text()  # its gate reads this file
    rig.now = time.time()
    reading(rig, 96, 120)
    rig.sup.tick()
    assert pause.exists() and json.loads(pause.read_text())["resume_at"] == rig.now + 180
    rig.now += 31
    rig.sup.tick()
    states = {f["agent_id"]: f["state"] for f in rig.hub.states[-1][2]}
    assert states[aid] == "paused" and states[base[0]["agent_id"]] != "paused"
    assert "Usage pause" not in rig.tmux.pane(session, "boss")
    rig.now += 200
    reading(rig, 3, 18000)
    rig.sup.tick()
    assert not pause.exists()

"""BRAIN-BLIND: a member that holds brain:read is given the local Brain server, and one that cannot reach it is said."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from hub_teams import launcher
from hub_teams.registry import Registry
from hub_teams.spec import parse_spec, spec_dict_from_hub, spec_to_dict
from hub_teams.supervisor import TeamSupervisor
from tests.hub_teams.test_spec_charter import hub_payload

HUB = "http://127.0.0.1:8700"


def _spec(tmp_path, may_read: bool):
    home = tmp_path / "proj"
    payload = hub_payload("alpha-team", str(home))
    payload["members"][0]["brain"] = may_read
    d = spec_dict_from_hub(payload, [])
    return parse_spec(d, roots=(tmp_path,))


def test_only_a_member_with_the_right_gets_the_server(tmp_path, monkeypatch):
    monkeypatch.delenv("BRAIN_URL", raising=False)
    spec = _spec(tmp_path, True)
    assert [m.brain for m in spec.members].count(True) == 1
    assert parse_spec(spec_to_dict(spec), roots=(tmp_path,)) == spec  # the registry copy keeps it
    for m in spec.members:
        launcher.write_member_files(spec, m, HUB)
        got = json.loads((launcher.member_dir(spec, m) / "mcp.json").read_text())["mcpServers"]
        assert ("brain" in got) == m.brain
        if m.brain:
            assert got["brain"]["url"] == "http://127.0.0.1:8710/mcp"
            assert got["brain"]["headers"] == {
                "Authorization": "Bearer ${HUB_TOKEN}"
            }  # no token in the file
    assert (
        launcher.brain_address("https://hub.example.ts.net") == ""
    )  # another machine cannot reach it


def test_missing_silent_and_fine_are_told_apart(tmp_path):
    assert launcher.brain_state(tmp_path, lambda url: True) == "missing"
    (tmp_path / "mcp.json").write_text(
        json.dumps({"mcpServers": {"brain": {"url": "http://127.0.0.1:8710/mcp"}}})
    )
    asked = []
    assert launcher.brain_state(tmp_path, lambda url: asked.append(url) or False) == "silent"
    assert asked == ["http://127.0.0.1:8710/healthz"]
    assert launcher.brain_state(tmp_path, lambda url: True) == "ok"


def test_a_team_saved_without_the_right_gets_it_from_the_hubs_word(tmp_path, monkeypatch):
    """The host saves a team when it is made or edited; the right can be newer than that copy."""
    monkeypatch.delenv("BRAIN_URL", raising=False)
    spec = _spec(tmp_path, False)
    spec.team_dir.mkdir(parents=True)
    reg = Registry(tmp_path / "state", roots=(tmp_path,))
    reg.save(spec, "running")
    who = spec.members[0].agent_id
    written = []

    def write_files(s, m):
        written.append(m.agent_id)
        launcher.write_member_files(s, m, HUB)

    host: Any = SimpleNamespace(
        reg=reg,
        launcher=SimpleNamespace(write_files=write_files),
        log=lambda *a, **k: None,
        _brain_said={},
    )
    assert TeamSupervisor.brain_rights(host, spec, "running") is spec  # the hub has not said
    host._brain_said[spec.slug] = {who}
    got = TeamSupervisor.brain_rights(host, spec, "running")
    assert written == [who] and got.members[0].brain
    saved = reg.load(spec.slug)
    assert saved and saved[0] == got
    mcp = json.loads((launcher.member_dir(got, got.members[0]) / "mcp.json").read_text())
    assert "brain" in mcp["mcpServers"]
    assert TeamSupervisor.brain_rights(host, got, "running") is got and written == [who]  # once
    host._brain_said[spec.slug] = set()  # the right is taken back
    assert not TeamSupervisor.brain_rights(host, got, "running").members[0].brain
    mcp = json.loads((launcher.member_dir(got, got.members[0]) / "mcp.json").read_text())
    assert "brain" not in mcp["mcpServers"]

"""BRAIN-BLIND: a member that holds brain:read is given the local Brain server, and one that cannot reach it is said."""

from __future__ import annotations

import json

from hub_teams import launcher
from hub_teams.spec import parse_spec, spec_dict_from_hub, spec_to_dict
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

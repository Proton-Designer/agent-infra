"""CHANNEL-PLUGIN: when the agent-hub plugin carries the hub, its tools are `mcp__plugin_agent-hub_hub__*`, not `mcp__hub__*`.
What is keyed on the tool name must know both."""

from __future__ import annotations

import json

from hub_teams import launcher
from hub_teams.spec import parse_spec
from tests.hub_teams.test_spec_charter import base


def test_the_evidence_hook_matches_the_hub_tools_under_both_names(tmp_path):
    spec = parse_spec(base(tmp_path), roots=(tmp_path,))
    cfg = launcher.render_settings(spec, spec.members[1])
    matchers = [h["matcher"] for h in cfg["hooks"]["PostToolUse"]]
    assert any("mcp__hub__.*" in m and "mcp__plugin_agent-hub_hub__.*" in m for m in matchers), (
        json.dumps(matchers)
    )

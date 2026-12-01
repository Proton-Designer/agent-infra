"""TASK-188: the pipeline rule is in every charter surface and in the SessionStart grounding (hard, for leads and members)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from hub_teams import charter
from tests.hub_teams.test_spec_charter import spec_for

HOOK = Path(__file__).resolve().parents[2] / "hub_teams" / "hooks" / "session_start.py"


def test_the_rule_is_hard_and_in_team_md_the_managed_block_and_the_adopted_note(tmp_path):
    spec = spec_for(tmp_path)
    r = charter.PIPELINE_RULE
    assert (
        "PIPELINE RULE (hard, no exceptions, leads included)" in r
        and "add_pipeline_task" in r
        and "move_task" in r
    )
    assert r in charter.render_team_md(spec) and r in charter.managed_block(spec)
    assert "scripts/team-task.sh" in r  # a file-board harness mirrors every move


def test_the_session_start_hook_injects_the_live_brief_or_names_the_rule_when_the_hub_is_down(
    tmp_path,
):
    env = {
        "AGENT_TEAM_DIR": str(tmp_path),
        "AGENT_TEAM_AGENT": "x-engineer-1",
        "HUB_URL": "http://127.0.0.1:9",
        "HUB_TOKEN": "t",
        "PATH": "/usr/bin:/bin",
    }
    out = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"source": "compact"}),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    text = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
    assert (
        "PIPELINE RULE (hard)" in text and "add_pipeline_task" in text
    )  # even with the hub unreachable the rule is there
    assert "open no card for it" in text  # a review is not a task
    assert "compact" in text

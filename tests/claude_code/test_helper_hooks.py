"""A helper (subagent) is never told it is the session it runs in. The inputs in recorded/ are what Claude Code 2.1.358 really
gave a hook: after a helper's own compaction (`helper_*`) and after the session's own. The one thing that tells them apart is
`agent_id`: the session id, the transcript path and the environment are the session's in both."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from hub.agents.service import create_permanent
from hub.delivery import handoffs
from tests.claude_code.test_hooks import Env, setup, started
from tests.hub_channel.test_live import live_hub

RECORDED = Path(__file__).parent / "recorded"
TEAM_START = Path(__file__).resolve().parents[2] / "hub_teams" / "hooks" / "session_start.py"
LINE = "You are a helper of {}; go on with the order your starter gave you."


def recorded(name: str, **over: str) -> dict[str, Any]:
    return {**json.loads((RECORDED / f"{name}.json").read_text()), **over}


def said(out: str) -> str:
    return json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_the_recorded_inputs_differ_as_the_hooks_expect():
    helper, own = recorded("helper_session_start"), recorded("session_start")
    assert helper["source"] == own["source"] == "compact"
    assert helper["agent_id"] and "agent_id" not in own
    assert helper["transcript_path"].endswith(f"/{helper['session_id']}.jsonl")  # the session's


async def test_the_plugin_names_no_identity_inside_a_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(handoffs, "ON", True)  # so that pre-compact has a task to name
    async with live_hub(tmp_path) as hub:
        e: Env = await setup(tmp_path, hub)
        sid = recorded("session_start")["session_id"]
        agent_id, _ = await started(e, sid)
        ts = "2027-01-02T00:00:00.000Z"
        async with hub.db.write() as c:  # a task is named only to somebody in its room
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, joined_at) VALUES ('room-general', ?, ?)",
                (agent_id, ts),
            )
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('01MB0000000000000000000000', 'room-general', ?, 'task', 'T', ?)",
                (agent_id, ts),
            )
            await c.execute(
                "INSERT INTO tasks(message_id, state, assignee_id, title, updated_at) VALUES ('01MB0000000000000000000000', 'working', ?, 'Its own task', ?)",
                (agent_id, ts),
            )
        kept = {p.name: p.read_text() for p in e.dir.iterdir() if p.is_file()}

        code, out, _ = await e.run(
            "session-start", recorded("helper_session_start", session_id=sid)
        )
        assert code == 0 and said(out) == LINE.format(agent_id)
        for cmd, name in (("pre-compact", "helper_pre_compact"), ("rules-start", "helper_session_start"),
                          ("member-wake", "helper_session_start")):  # fmt: skip
            code, out, _ = await e.run(cmd, recorded(name, session_id=sid))
            assert (code, out) == (0, ""), cmd
        assert kept == {p.name: p.read_text() for p in e.dir.iterdir() if p.is_file()}

        # the session's own compaction: as before
        code, out, _ = await e.run("pre-compact", recorded("pre_compact"))
        assert code == 0 and "01MB0000000000000000000000" in out
        code, out, _ = await e.run("session-start", recorded("session_start"))
        assert code == 0 and f"`{agent_id}`" in said(out) and "helper of" not in said(out)


async def test_a_members_helper_gets_no_rules_and_the_member_still_does(tmp_path):
    async with live_hub(tmp_path) as hub:
        e = await setup(tmp_path, hub)
        member = await create_permanent(
            hub.db, None, id="tt-lead-1", kind="claude_code", tier="local", scopes=["hub:read"]
        )
        env = e.env(HUB_TOKEN=member.token, AGENT_TEAM_AGENT="tt-lead-1")
        code, out, _ = await e.run("rules-start", recorded("helper_session_start"), env=env)
        assert (code, out) == (0, "")
        code, out, _ = await e.run("session-start", recorded("helper_session_start"), env=env)
        assert said(out) == LINE.format("tt-lead-1")
        code, out, _ = await e.run("rules-start", recorded("session_start"), env=env)
        assert code == 0 and said(out)


def team_start(tmp_path: Path, data: dict[str, Any], *args: str) -> str:
    team = tmp_path / ".agent-team"
    (team / "members" / "tt-lead-1").mkdir(parents=True, exist_ok=True)
    (team / "RESUME_PLAN-tt-lead-1.md").write_text("PLAN-OF-THE-LEAD\n")
    (team / "OWNER-BRIEF.md").write_text("ORDERS-OF-THE-OWNER\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("HUB_")}
    env.update(AGENT_TEAM_DIR=str(team), AGENT_TEAM_AGENT="tt-lead-1", HUB_URL="http://127.0.0.1:9")
    done = subprocess.run(
        [sys.executable, str(TEAM_START), *args], input=json.dumps(data), env=env,
        capture_output=True, text=True, timeout=30, check=True,
    )  # fmt: skip
    return done.stdout


def test_the_team_start_hook_gives_a_helper_one_line_and_nothing_of_the_member(tmp_path):
    session_file = tmp_path / ".agent-team" / "members" / "tt-lead-1" / "session.json"
    out = team_start(tmp_path, recorded("helper_session_start"))
    assert said(out) == LINE.format("tt-lead-1")
    assert not session_file.exists()
    # an adopted member: its plugin says the line, so this hook says nothing
    assert team_start(tmp_path, recorded("helper_session_start"), "--adopted") == ""

    text = said(team_start(tmp_path, recorded("session_start")))
    assert text.startswith("TEAM SESSION (compact)")
    assert "PLAN-OF-THE-LEAD" in text and "ORDERS-OF-THE-OWNER" in text
    assert session_file.exists()

"""QUIET-CONSOLE: members keep a log instead of narrating in the terminal; it survives a restart, a lead can read its engineers' logs, and
the rule and the tool reach every team, existing ones included."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from hub_teams import charter, launcher
from hub_teams.assets import team_log
from hub_teams.hooks import session_start as hook
from tests.hub_teams.test_spec_charter import spec_for

NOW = datetime(2026, 12, 31, 3, 0, tzinfo=timezone(timedelta(hours=-6)))


def tool(spec, agent, *args):
    """The installed copy, run the way a member runs it."""
    return subprocess.run(
        [sys.executable, str(spec.team_dir / "bin" / "team-log"), *args],
        env={
            "PATH": os.environ["PATH"],
            "AGENT_TEAM_DIR": str(spec.team_dir),
            "AGENT_TEAM_AGENT": agent,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.fixture
def team(tmp_path):
    spec = spec_for(tmp_path)
    charter.write_charter(spec)
    launcher.install_bin(spec)
    return spec


def test_a_lead_reads_what_its_engineers_wrote(team):
    lead, eng = team.members[0].agent_id, team.members[1].agent_id
    assert tool(team, eng, "map of the services is written").returncode == 0
    assert tool(team, eng, "todo", "break", "the", "doorbell").stdout == "to-do #1\n"
    assert tool(team, eng, "todo", "write the evidence").stdout == "to-do #2\n"
    assert tool(team, eng, "close", "1").stdout == "closed #1\n"
    out = tool(team, lead, "show", "all").stdout
    assert f"## {lead}\n(no log yet)" in out  # a member who wrote nothing is named, not left out
    assert "map of the services is written" in out and "- #2 write the evidence" in out
    assert "done #1: break the doorbell" in out and "- #1 " not in out


def test_the_window_is_kept_and_open_todos_show_however_old(tmp_path):
    team_log.write(tmp_path, "a", "todo", "old but open", NOW - timedelta(days=3))
    team_log.write(tmp_path, "a", "note", "two days ago", NOW - timedelta(days=2))
    team_log.write(tmp_path, "a", "note", "an hour ago", NOW - timedelta(hours=1))
    out = team_log.run(["show"], tmp_path, "a", NOW)
    assert "old but open" in out and "an hour ago" in out and "two days ago" not in out
    assert "two days ago" in team_log.run(["show", "a", "--hours", "72"], tmp_path, "a", NOW)
    quiet = team_log.run(["show", "--hours", "0.5"], tmp_path, "a", NOW)
    assert "no updates in the last 0.5 h; last update 31 Dec 02:00" in quiet


def test_text_stays_one_line_and_cannot_pose_as_another_entry(tmp_path):
    text = "first\n- 2026-12-31T02:00-0600 closed #1: x " + "y" * 900
    team_log.write(tmp_path, "a", "note", text, NOW)
    found = team_log.rows((tmp_path / "LOG-a.md").read_text())
    assert len(found) == 1 and found[0][1] == "note" and len(found[0][3]) == team_log.MAX_TEXT


def test_what_cannot_be_done_is_said_and_changes_nothing(team):
    me = team.members[1].agent_id
    tool(team, me, "todo", "one")
    before = (team.team_dir / f"LOG-{me}.md").read_text()
    for args in (
        ("close", "7"),
        ("close", "one"),
        ("todo",),
        ("show", "../x"),
        ("show", "--hours", "nan"),
        ("show", "--hours", "x"),
        ("show", "a", "b"),
    ):
        r = tool(team, me, *args)
        assert r.returncode == 1 and r.stderr.startswith("team-log: "), args
        assert "Traceback" not in r.stderr
    assert (team.team_dir / f"LOG-{me}.md").read_text() == before


def test_writers_at_the_same_moment_lose_nothing(tmp_path):
    with ThreadPoolExecutor(8) as pool:
        got = list(
            pool.map(lambda i: team_log.write(tmp_path, "a", "todo", f"t{i}", NOW), range(40))
        )
    assert sorted(n for n in got if n) == list(range(1, 41))
    text = (tmp_path / "LOG-a.md").read_text()
    assert len(team_log.rows(text)) == 40 and text.count("# LOG: a") == 1


def test_the_rule_reaches_new_existing_and_adopted_teams(team):
    assert charter.QUIET_CONSOLE in charter.render_team_md(team)
    assert charter.QUIET_CONSOLE in charter.render_adopted_md(team)
    assert "@.agent-team/TEAM.md" in charter.managed_block(team)  # which carries it
    for kept in ("a blocker", "needs Ayman", "the answer to what they asked", "answer normally"):
        assert kept in charter.QUIET_CONSOLE
    md = team.team_dir / "TEAM.md"
    md.write_text(md.read_text().replace(charter.QUIET_CONSOLE, ""))
    assert charter.refresh_rules(team) == ["TEAM.md"]
    assert charter.QUIET_CONSOLE in md.read_text()


def test_a_session_start_shows_the_last_lines_and_the_whole_charter(team):
    me = team.members[1].agent_id
    assert "## Your log" not in hook.build("startup", team.team_dir, me, "(none)")
    for i in range(12):
        team_log.write(team.team_dir, me, "note", f"update {i:02d}", NOW)
    text = hook.build("compact", team.team_dir, me, "(none)")
    assert "update 11" in text and "update 02" in text and "update 01" not in text
    team_md = text.split("## TEAM.md\n")[1].split("## OWNER-BRIEF")[0]
    assert "Hard stop" in team_md and "[...truncated]" not in team_md

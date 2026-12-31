"""START-TEXT: Claude Code shows a hook's text only up to 10,000 characters; of a longer one the session gets a 2 KB preview and a file
path. So a member's start text always fits, with what it cannot do without in it, however large its files have grown."""

from __future__ import annotations

import io
import json
import re

import pytest

from hub_teams import charter
from hub_teams.hooks import session_start as hook
from tests.hub_teams.test_spec_charter import spec_for

SHOWN_WHOLE = 10_000  # characters: what Claude Code still shows


@pytest.fixture
def team(tmp_path):
    spec = spec_for(tmp_path)
    charter.write_charter(spec)
    return spec


def grown(spec, agent: str) -> None:
    """Files as they are in a team that has worked for weeks (Tenure, 31 Dec 2026: a plan of 170 KB, a brief of 9 KB)."""
    d = spec.team_dir
    old = "\n".join(f"## UPDATE {n}\nold line {n} ä→ü" for n in range(8000))
    # members differ: the newest on top, or at the bottom
    (d / f"RESUME_PLAN-{agent}.md").write_text(
        f"## UPDATE newest\nNEXT STEP: merge card 7\n{old}\n## Newest state, replaces the above\nNEXT STEP: ship card 9\n"
    )
    orders = "\n".join(f"- order {n}: something he said in autumn" for n in range(300))
    (d / "OWNER-BRIEF.md").write_text(
        f"# OWNER-BRIEF\n{orders}\n- NEWEST ORDER: no security work\n"
    )
    log = "\n".join(f"- 2026-12-31T03:00-0600 note: {n} " + "w" * 400 for n in range(50))
    (d / f"LOG-{agent}.md").write_text(log + "\n- 2026-12-31T03:09-0600 note: LAST UPDATE\n")
    rows = [
        {"title": f"goal {n}", "definition_of_done": "d" * 300, "due_at": None} for n in range(20)
    ]
    (d / "directives.json").write_text(json.dumps(rows))


TASKS = "TASK ONE waits for you\n" + "\n".join(f"- card {n} " + "t" * 60 for n in range(200))


@pytest.mark.parametrize("imported", [True, False])
def test_the_text_is_shown_whole_with_plan_tasks_and_newest_order(team, imported):
    me = team.members[1].agent_id
    grown(team, me)
    if not imported:
        (team.home_dir / "CLAUDE.md").write_text("# a repository of its own\n")
    text = hook.build("compact", team.team_dir, me, TASKS)
    assert len(text) <= hook.size(text) <= hook.LIMIT < SHOWN_WHOLE
    for kept in (
        me,
        "NEXT STEP: merge card 7",
        "NEXT STEP: ship card 9",
        "TASK ONE",
        "NEWEST ORDER",
        "LAST UPDATE",
        "goal 0",
    ):
        assert kept in text, kept
    # what matters most comes first, and nothing is cut in silence
    order = [text.index(t) for t in ("Who you are", "RESUME_PLAN (", "Your open tasks", "OWNER")]
    assert order == sorted(order)
    for file in (f"RESUME_PLAN-{me}.md", "OWNER-BRIEF.md", f"LOG-{me}.md"):
        assert re.search(rf"left out: read \S*{re.escape(file)}", text), file
    assert text.endswith("then continue.")


def test_small_files_are_there_whole_and_nothing_is_called_left_out(team):
    me = team.members[1].agent_id
    plan = (
        "- Exact next step: " + "p" * 3500
    )  # over its own share: it takes what the others leave free
    (team.team_dir / f"RESUME_PLAN-{me}.md").write_text(plan)
    text = hook.build("startup", team.team_dir, me, "(none)")
    assert plan in text and "is left out: read" not in text and "[left out" not in text


def test_the_charter_is_not_repeated_where_claude_md_imports_it(team):
    me = team.members[1].agent_id
    assert "CLAUDE.md imports it" in hook.build("startup", team.team_dir, me, "(none)")
    (team.home_dir / "CLAUDE.md").unlink()
    text = hook.build("startup", team.team_dir, me, "(none)")
    assert "## Hierarchy (who reports to whom)" in text and "CLAUDE.md imports it" not in text


@pytest.mark.parametrize(("length", "there"), [(500, True), (30_000, False)])
def test_a_brain_index_never_pushes_the_text_over_the_limit(
    team, monkeypatch, capsys, length, there
):
    me = team.members[1].agent_id
    grown(team, me) if not there else None
    monkeypatch.setenv("AGENT_TEAM_DIR", str(team.team_dir))
    monkeypatch.setenv("AGENT_TEAM_AGENT", me)
    monkeypatch.setenv("HUB_TOKEN", "")
    monkeypatch.setattr("sys.stdin", io.StringIO('{"source":"compact"}'))
    monkeypatch.setattr(hook, "brain_index", lambda *a: "BRAIN INDEX " + "i" * length)
    assert hook.main() == 0
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert ("BRAIN INDEX iii" in text) is there and ("search_notes" in text) is not there
    assert len(text) < SHOWN_WHOLE


@pytest.mark.parametrize("keep", ["head", "tail", "both"])
def test_a_cut_keeps_whole_lines_and_never_breaks_a_character(keep):
    text = "\n".join(f"{n} ä→" for n in range(500))
    got = hook.cut(text, 300, "the file", keep)
    lines, whole = [x for x in got.splitlines() if "left out" not in x], text.splitlines()
    assert set(lines) <= set(whole) and hook.size("\n".join(lines)) <= 300
    assert (lines[0] == whole[0]) is (keep != "tail")
    assert (lines[-1] == whole[-1]) is (keep != "head")
    assert hook.size(hook.cut(text, 0, "the file", keep)) < 60  # no room: only the note

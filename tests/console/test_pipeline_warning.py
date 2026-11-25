"""TASK-188: the team page shows "Working on: <its in-progress task>" and an untracked-work warning (agent card + pipeline header)."""

from __future__ import annotations

from hub.console import teams_data as td
from hub.dashboard.router import templates


def member(**kw):
    return {"agent_id": "x-eng-1", "name": "Eng", "role_title": "Engineer", "status": "busy", "model": "sonnet", "ctx_pct": 10, "last_active": "1m ago",
            "working_on": None, "untracked_since": None, **kw}  # fmt: skip


def html(name, **ctx):
    return templates.env.get_template(name).render(**ctx)


def test_agent_card_shows_working_on_and_the_untracked_warning_only_when_untracked():
    ok = html(
        "console/teams/_agents_grid.html",
        team={"color": "blue", "members": [member(working_on="Ship the thing")]},
    )
    assert "Working on: Ship the thing" in ok and "untracked work" not in ok
    bad = html(
        "console/teams/_agents_grid.html",
        team={"color": "blue", "members": [member(untracked_since="2026-11-25T10:00:00.000Z")]},
    )
    assert "Working on: —" in bad and "⚠ untracked work" in bad and "data-untracked" in bad


def test_pipeline_header_names_the_untracked_members():
    team = {
        "id": "kg2",
        "color": "blue",
        "members": [
            member(untracked_since="2026-11-25T10:00:00.000Z"),
            member(agent_id="y", name="Other"),
        ],
    }
    h = html("console/teams/_pipeline.html", team=team, tasks=[], td=td, who="")
    assert "untracked work: Eng" in h and "Other" not in h.split("untracked work:")[1].split("<")[0]
    clean = html(
        "console/teams/_pipeline.html",
        team={**team, "members": [member()]},
        tasks=[],
        td=td,
        who="",
    )
    assert "untracked work" not in clean

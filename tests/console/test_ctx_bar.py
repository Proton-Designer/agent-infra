"""TASK-194: the context bar and label on the agent cards and team pages: green/amber/red, grey unknown (never 0), the age when stale."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.agents import ctx
from hub.dashboard.router import templates

NOW = datetime(2026, 11, 25, 20, 0, tzinfo=UTC)


def iso(sec_ago):
    return (
        (NOW - timedelta(seconds=sec_ago)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def card(view, kind="claude_code"):
    c = {"id": "cc-x", "name": "cc-x", "kind": kind, "icon": "terminal", "tier": "local", "lifecycle": "permanent", "status": "idle", "reach": None, "seen": "1m",
         "task": "", "linked_task": None, "wake": "none", "wake_last": None, "channels": [], "channels_more": 0, "token": None, "pp": None, "plumbing": False, "ctx": view}  # fmt: skip
    return templates.env.get_template("console/_agent_card.html").render(c=c, team_of={})


def test_the_card_shows_a_coloured_bar_and_the_percent_with_its_age_when_stale():
    ok = card(ctx.choose(None, None, {"ctx_pct": 30.0, "reported_at": iso(5)}, NOW))
    assert (
        'class="t-ctx ok"' in ok
        and "30% context" in ok
        and "min ago" not in ok.split("30% context")[1][:40]
    )
    warn = card(ctx.choose(None, None, {"ctx_pct": 60.0, "reported_at": iso(5)}, NOW))
    assert "t-ctx warn" in warn
    bad = card(ctx.choose(None, None, {"ctx_pct": 71.0, "reported_at": iso(5)}, NOW))
    assert "t-ctx bad" in bad and 'data-ctx="bad"' in bad
    stale = card(ctx.choose(None, None, {"ctx_pct": 30.0, "reported_at": iso(600)}, NOW))
    assert "30% context · 10 min ago" in stale


def test_unknown_is_a_grey_bar_with_the_reason_never_a_zero_percent():
    unk = card(
        ctx.choose(
            None,
            None,
            {"ctx_pct": None, "reported_at": iso(5), "reason": "window of this model is unknown"},
            NOW,
        )
    )
    assert (
        "t-ctx unknown" in unk
        and "context unknown" in unk
        and "0%" not in unk
        and "window of this model is unknown" in unk
    )
    cloud = card(ctx.choose(None, None, None, NOW, reports=False), kind="chatgpt")
    assert "t-ctx unknown" in cloud and "not reported by this app" in cloud
    assert "ctx-row" not in card(
        None, kind="sdk_worker"
    )  # an agent that cannot report has no row at all


def test_team_pages_use_the_same_bar_and_label():
    from hub.dashboard.router import templates as t

    m = {"agent_id": "a", "name": "A", "role_title": "Eng", "status": "busy", "model": "sonnet", "ctx_pct": None, "ctx": ctx.choose(None, None, None, NOW), "last_active": "1m ago", "working_on": None, "untracked_since": None}  # fmt: skip
    h = t.env.get_template("console/teams/_agents_grid.html").render(
        team={"color": "blue", "members": [m]}
    )
    assert "t-ctx unknown" in h and "unknown ctx" in h and "0% ctx" not in h
    m2 = {**m, "ctx_pct": 72.0, "ctx": ctx.choose(72, iso(5), None, NOW)}
    assert "t-ctx bad" in t.env.get_template("console/teams/_agents_grid.html").render(
        team={"color": "blue", "members": [m2]}
    )

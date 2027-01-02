"""PLAN-PROJECTION: where the week ends at its average rate so far, what a day may still cost, and the pace in plain words."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from jinja2 import Environment, FileSystemLoader

from hub.console import plan_meter

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)  # a Wednesday
ROOT = Path(__file__).resolve().parents[2]


def at(days_left: float, used: float, zone: str = "UTC") -> dict:
    resets = (NOW + timedelta(days=days_left)).isoformat()
    return plan_meter.projection(used, resets, ZoneInfo(zone), NOW)


@pytest.mark.parametrize("hours", [0, 1, 11.9])
def test_the_start_of_a_week_is_too_early(hours):
    assert at(7 - hours / 24, 5) == {"text": "Too early to project", "hot": False}


def test_twelve_hours_in_is_enough():
    assert at(6.5, 5)["text"].startswith("On pace for ~70% by Wed 12:00 AM UTC")


def test_mid_week_under_pace():
    # 3.5 of 7 days gone, 30% used: 60% at the reset, 70% left over 3.5 days
    assert at(3.5, 30) == {
        "text": "On pace for ~60% by Sun 12:00 AM UTC · room for ~20% a day",
        "hot": False,
    }


def test_ninety_percent_is_amber_but_does_not_run_out():
    got = at(3.5, 47)
    assert got["hot"] and "~94%" in got["text"] and "run out" not in got["text"]
    assert not at(3.5, 44)["hot"]  # 88%


def test_over_pace_says_when_it_runs_out():
    # 2 of 7 days gone, 50% used: 25% a day, so the other 50% is gone 2 days from now: Friday
    got = at(5, 50)
    assert got == {
        "text": "On pace for >100% by Mon 12:00 PM UTC · room for ~10% a day · would run out ~Fri",
        "hot": True,
    }


def test_the_projection_says_ct_in_central():
    assert " by Sat 6:00 PM CT" in at(3.5, 30, "America/Chicago")["text"]


def test_the_day_is_the_viewers():
    assert at(5, 50, "Pacific/Kiritimati")["text"].endswith("would run out ~Sat")


def test_all_used_up():
    got = at(2, 100)
    assert got["hot"] and got["text"].endswith("nothing left until then")
    assert "a day" not in got["text"] and "run out" not in got["text"]


@pytest.mark.parametrize("days_left", [0.04, 0, -1])
def test_at_the_reset_no_daily_figure_promises_more_than_is_left(days_left):
    got = at(days_left, 60)
    assert "room for ~40% until then" in got["text"] and "a day" not in got["text"]
    assert "~60%" in got["text"] and not got["hot"]


@pytest.mark.parametrize(
    "points, said",
    [
        (None, ""),
        (0, "on even pace"),
        (1, "1 point over even pace"),
        (10, "10 points over even pace"),
        (-5, "5 points under even pace (room to spare)"),
    ],
)
def test_the_pace_in_plain_words(points, said):
    assert plan_meter._pace(points) == said


@pytest.mark.parametrize("hot", [False, True])
def test_the_meter_shows_the_line_and_no_sparkline(hot):
    env = Environment(loader=FileSystemLoader(ROOT / "hub/dashboard/templates"), autoescape=True)
    week = {"used_pct": 30, "elapsed_pct": 50, "resets": "Sun", "pace": "", "projection": {"text": "P & Q", "hot": hot}}  # fmt: skip
    meter = {"account": "main", "state": "NORMAL", "chip": "Normal", "updated": "", "five": None, "week": week}  # fmt: skip
    html = env.get_template("console/_plan_meter.html").render(plan=[meter])
    assert (
        f'<span class="pm-proj{" hot" if hot else ""}" data-qa="plan-projection">P &amp; Q</span>'
        in html
    )
    assert "polyline" not in html and "This week" not in html
    none = env.get_template("console/_plan_meter.html").render(plan=[{**meter, "week": None}])
    assert "plan-projection" not in none


@pytest.mark.guard
def test_the_status_legend_folds_behind_a_key_at_phone_width_only():
    env = Environment(loader=FileSystemLoader(ROOT / "hub/dashboard/templates"), autoescape=True)
    html = env.from_string(
        '{% from "console/teams/_macros.html" import status_help %}{{ status_help() }}'
    ).render()
    key = '<details class="t-key" id="t-key" hx-preserve="true" data-qa="status-key"><summary>Status key</summary></details><div class="t-legend"'
    assert html.startswith(
        key
    )  # closed by default; the legend is its next sibling and still in the page
    assert html.count('class="t-legend"') == 1 and "Provisioning" in html and "Archived" in html
    css = (ROOT / "hub/dashboard/static/teams.css").read_text()
    wide, phone = css.split("@media (max-width:640px) {\n  .t-key", 1)
    assert ".t-key { display:none; }" in wide and "+ .t-legend { display:none" not in wide
    assert ".t-key:not([open]) + .t-legend { display:none; }" in phone.split("\n}\n", 1)[0]


@pytest.mark.guard
def test_the_plan_meter_has_these_places_only():
    pages = ROOT / "hub/dashboard/templates/console"
    included = sorted(
        p.name for p in pages.rglob("*.html") if '"console/_plan_meter.html"' in p.read_text()
    )
    # the old Home, the Board's, and (NEW-HOME) the box a press on the side menu's plans opens
    assert included == ["_body.html", "_home_cards.html", "_side_plan.html"]
    assert "plan_meter" not in (ROOT / "hub/console/agents_router.py").read_text()

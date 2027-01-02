"""PLANS: one card on Home with every expected Claude account, read or not; and the plugin reads a session's figures from the
session's own config folder."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from jinja2 import Environment, FileSystemLoader

from hub.config import Settings
from hub.console import plan_meter
from tests.delivery.test_plan import Hub, on, usage, week  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def draw(plan: list[dict]) -> str:
    env = Environment(loader=FileSystemLoader(ROOT / "hub/dashboard/templates"), autoescape=True)
    return env.get_template("console/_plan_meter.html").render(plan=plan)


def test_the_names_come_from_one_setting(monkeypatch):
    assert Settings(_env_file=None).plan_accounts == ["main=Plan 1", "claude-b=Plan 2"]  # type: ignore[call-arg]
    monkeypatch.setenv("HUB_PLAN_ACCOUNTS", "main=Atlas, claude-b=Sage")
    assert Settings(_env_file=None).plan_accounts == ["main=Atlas", "claude-b=Sage"]  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_an_account_never_read_keeps_its_place_and_says_how_to_sign_in(on: Hub):  # noqa: F811
    async def meters() -> list[dict]:
        return await plan_meter.meters(on.db, on.app.state, ZoneInfo("UTC"))

    first, second = await meters()
    assert (first["name"], first["missing"], first["signin"]) == ("Plan 1", True, False)
    assert (second["name"], second["missing"], second["signin"]) == ("Plan 2", True, True)
    a = await on.make("a1")
    await usage(on, a, 22, **week(20, 50))  # under even pace: no words about it
    first, second = await meters()
    assert not first["missing"] and second["missing"]
    assert (first["week"]["pace"], first["week"]["projection"]) == ("", None)
    html = draw([first, second])
    assert html.count('data-qa="plan-meter"') == 1 and html.count('data-qa="plan-account"') == 2
    assert "Not signed in on the Mini yet" in html and "@" not in html
    assert "plan-projection" not in html and "even pace" not in html.split("<rect")[0]


def _hook():
    path = ROOT / "integrations/claude-code/plugin/scripts/hub_hook.py"
    spec = importlib.util.spec_from_file_location("hub_hook_plans", path)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def _answered(folder, at: str) -> str:
    """A transcript whose last answer from Claude was at `at`, with an API error after it."""
    lines = [
        {"type": "assistant", "timestamp": at, "message": {"model": "claude-x"}},
        {
            "type": "assistant",
            "timestamp": "2099-01-01T00:00:00Z",
            "message": {"model": "<synthetic>"},
        },
        {"type": "user"},
    ]
    path = folder / "transcript.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return str(path)


def test_the_hook_dates_a_reading_by_the_last_answer_and_takes_one_window(monkeypatch, tmp_path):
    hook = _hook()
    monkeypatch.setenv("HUB_STATUSLINE_DIR", str(tmp_path))
    answered = 1798797600.0  # 2027-01-01T10:00:00Z
    session = {
        "rate_limits": {"seven_day": {"used_percentage": 21}},
        "captured_at": answered + 36000,  # redrawn ten hours later
        "transcript_path": _answered(tmp_path, "2027-01-01T10:00:00.000Z"),
    }
    saved = tmp_path / "s1.json"
    saved.write_text(json.dumps(session))
    got = hook.usage_reading("s1")
    assert (got["captured_at"], got["seven_day_pct"], got["five_hour_pct"]) == (answered, 21, None)
    for broken in (
        {**session, "rate_limits": {}},  # neither window
        {**session, "transcript_path": str(tmp_path / "gone.jsonl")},
        {k: v for k, v in session.items() if k != "transcript_path"},
    ):
        saved.write_text(json.dumps(broken))
        assert hook.usage_reading("s1") is None  # never as new as its redraw


def test_a_sessions_figures_are_read_from_its_own_config_folder(monkeypatch, tmp_path):
    hook = _hook()
    for name in ("HUB_STATUSLINE_DIR", "HUB_ACCOUNT", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    transcript = _answered(tmp_path, "2027-01-01T10:00:00Z")
    for folder, pct in ((".claude", 11), (".claude-b", 77)):
        d = tmp_path / folder / "statusline-sessions"
        d.mkdir(parents=True)
        limits = {"five_hour": {"used_percentage": pct}}
        (d / "s1.json").write_text(
            json.dumps({"rate_limits": limits, "captured_at": 1, "transcript_path": transcript})
        )
    assert (hook.usage_reading("s1")["five_hour_pct"], hook.account_label()) == (11, "main")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-b"))
    assert (hook.usage_reading("s1")["five_hour_pct"], hook.account_label()) == (77, "claude-b")

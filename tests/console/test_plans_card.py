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


def test_a_sessions_figures_are_read_from_its_own_config_folder(monkeypatch, tmp_path):
    hook = _hook()
    for name in ("HUB_STATUSLINE_DIR", "HUB_ACCOUNT", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    for folder, pct in ((".claude", 11), (".claude-b", 77)):
        d = tmp_path / folder / "statusline-sessions"
        d.mkdir(parents=True)
        limits = {"five_hour": {"used_percentage": pct}}
        (d / "s1.json").write_text(json.dumps({"rate_limits": limits, "captured_at": 1}))
    assert (hook.usage_reading("s1")["five_hour_pct"], hook.account_label()) == (11, "main")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-b"))
    assert (hook.usage_reading("s1")["five_hour_pct"], hook.account_label()) == (77, "claude-b")

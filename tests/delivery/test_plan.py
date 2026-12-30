"""PLAN-METER: usage is per account, unknown is never plenty, weekly pace, one line per change of state."""

from __future__ import annotations

import importlib.util
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.delivery import plan, quota
from tests.delivery.conftest import Hub
from tests.delivery.test_quota import on, usage  # noqa: F401  (a hub with quota-aware delivery on)


def week(pct: float, elapsed: float) -> dict:
    """Weekly figures `pct` used with `elapsed` % of the 7 days gone."""
    return {
        "seven_day_pct": pct,
        "seven_day_resets_at": time.time() + (1 - elapsed / 100) * 7 * 86400,
    }


def test_states_and_pace():
    now = datetime(2026, 1, 8, tzinfo=UTC)
    at = (now + timedelta(days=3.5)).isoformat().replace("+00:00", "Z")  # half the week gone
    j = plan.judge(20, 40, at, now)
    assert (j["state"], j["pace_ratio"], j["elapsed_pct"], j["ahead_points"]) == (
        "NORMAL",
        0.8,
        50.0,
        -10,
    )
    assert plan.judge(20, 60, at, now)["state"] == "CONSERVE"
    assert plan.judge(80, 40, at, now)["state"] == "CONSERVE"
    assert (
        plan.judge(20, 95, at, now)["state"] == "EXHAUSTED" == plan.judge(95, 1, at, now)["state"]
    )
    assert plan.judge(None, 40, at, now)["state"] == "UNKNOWN"
    early = (now + timedelta(days=6.9)).isoformat().replace("+00:00", "Z")
    assert plan.judge(10, 5, early, now)["state"] == "NORMAL"  # a few % on day one is not "ahead"
    assert plan.judge(10, None, None, now)["state"] == "NORMAL"


@pytest.mark.asyncio
async def test_usage_is_per_account_and_stale_or_reset_is_unknown(on: Hub):  # noqa: F811
    a, b, c = [await on.make(x) for x in ("a1", "b1", "c1")]
    await usage(on, a, 20, age=60, **week(30, 50))
    await usage(on, b, 40, age=10, **week(31, 50))  # the highest of the account speaks
    await usage(on, c, 90, account="work", **week(90, 50))
    main = await plan.usage(on.db)
    assert main["state"] == "NORMAL" and main["five_hour"] is not None
    assert main["five_hour"]["used_pct"] == 40 and main["seven_day"] is not None
    assert main["seven_day"]["used_pct"] == 31 and main["seven_day"]["ahead_points"] == -19
    assert (await plan.usage(on.db, "work"))["state"] == "CONSERVE"
    later = datetime.now(UTC) + timedelta(seconds=plan.STALE_S + 60)
    stale = await plan.usage(on.db, now=later)
    assert (stale["state"], stale["five_hour"], stale["seven_day"]) == ("UNKNOWN", None, None)
    assert (await plan.usage(on.db, "nobody"))["state"] == "UNKNOWN"
    for t in (a, b):  # those windows are over: their figures say nothing
        await usage(on, t, 99, resets_in=-5)
    assert (await plan.usage(on.db))["state"] == "UNKNOWN"
    points = await on.db.fetchone("SELECT COUNT(*) AS n FROM plan_readings")
    assert points is not None and points["n"] >= 2


@pytest.mark.asyncio
async def test_an_idle_sessions_old_figures_do_not_make_the_plan_look_healthy(on: Hub):  # noqa: F811
    a, b = [await on.make(x) for x in ("a1", "b1")]
    ends = {"five_hour_resets_at": time.time() + 3600, **week(30, 50)}
    await usage(on, a, 96, age=60, **ends)
    await usage(on, b, 4, **ends)
    got = await plan.usage(on.db)
    assert got["state"] == "EXHAUSTED" and got["five_hour"] is not None
    assert got["five_hour"]["used_pct"] == 96
    point = await on.db.fetchone("SELECT COUNT(*) AS n FROM plan_readings")
    last = await on.db.fetchone("SELECT five_hour_pct AS f FROM plan_readings ORDER BY at DESC")
    assert point is not None and point["n"] >= 1 and last is not None and last["f"] == 96
    later = datetime.now(UTC) + timedelta(seconds=plan.STALE_S - 30)  # a's reading is now old
    assert (await plan.usage(on.db, now=later))["state"] == "EXHAUSTED"


@pytest.mark.asyncio
async def test_a_conserving_plan_makes_delivery_lite_for_its_own_agents_only(on: Hub):  # noqa: F811
    a, b, c = [await on.make(x) for x in ("a1", "b1", "c1")]
    await usage(on, a, 10, **week(70, 50))  # ahead of pace
    await usage(on, c, 10, account="work", **week(10, 50))
    assert await quota.lite(on.db, "a1") is True
    assert await quota.lite(on.db, "c1") is False and await quota.lite(on.db, "b1") is False


@pytest.mark.asyncio
async def test_a_change_of_state_is_said_once(on: Hub):  # noqa: F811
    a = await on.make("a1")

    async def said() -> list[str]:
        rows = await on.db.fetchall(
            "SELECT json_extract(data,'$.alert') AS a FROM messages WHERE room_id='room-ops' ORDER BY seq"
        )
        return [r["a"] for r in rows if str(r["a"]).startswith("plan_")]

    await usage(on, a, 10, **week(20, 50))
    assert await plan.watch(on.db, None) == [] == await said()
    await usage(on, a, 85, **week(20, 50))
    for _ in range(3):
        await plan.watch(on.db, None)
    assert await said() == ["plan_conserve"]
    await usage(on, a, 10, resets_in=9000, **week(20, 50))  # the next window
    await plan.watch(on.db, None)  # easing at once: not yet said
    assert await said() == ["plan_conserve"]
    async with on.db.write() as c:
        await c.execute("UPDATE plan_state SET changed_at='2020-01-01T00:00:00.000Z'")
    await plan.watch(on.db, None)
    assert await said() == ["plan_conserve", "plan_normal"]
    await plan.watch(on.db, None, datetime.now(UTC) + timedelta(days=1))  # unknown says nothing
    assert len(await said()) == 2


@pytest.mark.asyncio
async def test_rest_and_console(on: Hub):  # noqa: F811
    a = await on.make("a1")
    await usage(on, a, 22, **week(60, 50))
    r = (await on.client.get("/v1/plan/usage", headers=on.h(a))).json()
    assert r["enabled"] is True and r["state"] == "CONSERVE" and r["seven_day"]["pace_ratio"] == 1.2
    from hub.console import plan_meter

    m, other = await plan_meter.meters(on.db, on.app.state, __import__("zoneinfo").ZoneInfo("UTC"))
    assert other["missing"] and other["name"] == "Plan 2"
    assert m["chip"] == "Conserve" and m["week"]["pace"] == "10 points over even pace"
    assert (
        m["week"]["projection"]["text"].startswith("On pace for >100%") and "spark" not in m["week"]
    )
    off = on.app.state.settings.model_copy(update={"quota_aware": False})
    state = type("S", (), {"settings": off})()
    assert await plan_meter.meters(on.db, state, __import__("zoneinfo").ZoneInfo("UTC")) == []


def test_the_plugin_names_the_plan_by_its_config_folder(monkeypatch):
    """ "main" is left out of the report, so a hub that does not know the field still accepts it."""
    path = (
        Path(__file__).resolve().parents[2] / "integrations/claude-code/plugin/scripts/hub_hook.py"
    )
    spec = importlib.util.spec_from_file_location("hub_hook_plan", path)
    assert spec and spec.loader
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.delenv("HUB_ACCOUNT", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert hook.account_label() == "main"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
    assert hook.account_label() == "main"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/x/.claude-work two/")
    assert hook.account_label() == "claude-work-two"
    monkeypatch.setenv("HUB_ACCOUNT", "second")
    assert hook.account_label() == "second"

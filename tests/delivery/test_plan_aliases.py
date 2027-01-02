"""Another name a machine gives an account (its Claude folder) counts as that account, old rows too; no figure is ever guessed."""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from hub.config import Settings
from hub.console import plan_meter
from hub.delivery import plan, quota
from tests.delivery.conftest import Hub
from tests.delivery.test_plan import week
from tests.delivery.test_quota import on, usage  # noqa: F401  (a hub with quota-aware delivery on)

OTHER = "claude-account-b"


@pytest.fixture
def aliases():
    yield lambda: plan.configure_aliases([f"{OTHER}=claude-b", "nonsense", "=x"])
    plan.configure_aliases([])


async def box(hub) -> dict[str, dict]:
    return {
        m["account"]: m for m in await plan_meter.meters(hub.db, hub.app.state, ZoneInfo("UTC"))
    }


@pytest.mark.asyncio
async def test_a_reading_under_the_other_name_counts_for_the_account_old_row_included(
    on: Hub,  # noqa: F811
    aliases,
):
    mac, mini = [await on.make(x) for x in ("mac", "mini")]
    await usage(on, mac, 85, age=60, account=OTHER, **week(30, 50))  # stored before the setting
    assert set(await box(on)) == {"main", "claude-b", OTHER}
    await usage(on, mini, 10, account="claude-b", **week(30, 50))
    aliases()
    assert set(await box(on)) == {"main", "claude-b"}  # two, as there are two
    got = await plan.usage(on.db, "claude-b")
    assert got["five_hour"] is not None and got["five_hour"]["used_pct"] == 85
    assert got["state"] == "CONSERVE" and (await plan.usage(on.db, OTHER))["state"] == "CONSERVE"
    assert await plan.accounts(on.db) == ["claude-b"]
    # the holds of that agent follow the account's state
    assert await plan.account_of(on.db, "mac") == "claude-b"
    assert await quota.lite(on.db, "mac") and await quota.lite(on.db, "mini")


@pytest.mark.asyncio
async def test_a_new_reading_under_the_other_name_is_stored_as_the_account(on: Hub, aliases):  # noqa: F811
    aliases()
    mac = await on.make("mac")
    await usage(on, mac, 22, account=OTHER, **week(30, 50))
    row = await on.db.fetchone("SELECT account FROM agent_usage")
    point = await on.db.fetchone("SELECT account, five_hour_pct FROM plan_readings")
    assert row is not None and row["account"] == "claude-b"
    assert point is not None and (point["account"], point["five_hour_pct"]) == ("claude-b", 22)


@pytest.mark.asyncio
async def test_an_unknown_name_stays_its_own_and_visible(on: Hub, aliases):  # noqa: F811
    aliases()
    work = await on.make("w1")
    await usage(on, work, 44, account="work-laptop", **week(30, 50))
    got = await box(on)
    assert set(got) == {"main", "claude-b", "work-laptop"} and got["claude-b"]["missing"]
    assert await plan.account_of(on.db, "w1") == "work-laptop"


def test_the_setting_is_read_from_one_line(monkeypatch):
    monkeypatch.setenv("HUB_PLAN_ACCOUNT_ALIASES", "claude-account-b=claude-b, other=main")
    assert Settings().plan_account_aliases == ["claude-account-b=claude-b", "other=main"]

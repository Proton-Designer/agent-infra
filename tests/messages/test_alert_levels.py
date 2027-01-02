"""NIGHT-4 (item 27): every alert path has a level; with levels on only "now" rings; off and shadow change nothing."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.messages import attention
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.messages.test_attention import NOON, item, on  # noqa: F401

HUB_DIR = Path(__file__).resolve().parents[2] / "hub"
# how a subject key is written where an alert is raised
_SUBJECT = re.compile(
    r"""(?:subject(?:_key)?=\s*|"subject": |subject = |"alert": )f?["']([a-z_][a-z_-]*)[:"']"""
)
_OWN = re.compile(r"""f["'](needs-you|input|directive):\{""")


@pytest.mark.guard
def test_every_path_that_raises_an_alert_has_a_level():
    found = {
        m.group(1)
        for p in HUB_DIR.rglob("*.py")
        for rx in (_SUBJECT, _OWN)
        for m in rx.finditer(p.read_text())
    }
    assert {"needs-you", "stuck", "hubdown", "overload", "ask"} <= found  # the scan sees them
    missing = sorted(found - set(attention.LEVELS))
    assert not missing, f"give these a level in hub/messages/attention.py LEVELS: {missing}"
    assert set(attention.LEVELS.values()) <= set(attention.LEVEL_WORDS)


@pytest.mark.parametrize("mode,today_rings", [("off", True), ("shadow", True), ("on", False)])
async def test_with_levels_on_only_now_rings(on, mode, today_rings):  # noqa: F811
    await attention.set_level_mode(on.db, mode, "ayman", NOON)
    assert await item(on, attention.INTERRUPT, "stuck:a:b:1") is today_rings
    assert await item(on, attention.INTERRUPT, "item:1") is True  # his own reminder is `now`
    assert await item(on, attention.REPORT, "quota:a:1") is False


async def test_at_night_only_a_dead_hub_rings_when_levels_are_on(on):  # noqa: F811
    night = NOON + timedelta(hours=15)
    assert attention.quiet_until(night)
    await attention.set_level_mode(on.db, "on", "ayman", night)
    soon = (night + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    assert await item(on, attention.QUESTION, "item:2", now=night, deadline=soon) is False


async def test_what_the_levels_line_says_rings_at_any_hour_does(on):  # noqa: F811
    from hub.messages import system_posts

    night = NOON + timedelta(hours=15)
    await attention.set_level_mode(on.db, "on", "ayman", night)
    for source, rings in (
        (attention.HUB, True),
        (None, False),
    ):  # his own fresh message, an agent's
        async with on.db.write() as c:
            seq = await system_posts.dispatch_owner(
                c, "a has not read 1 message", {"alert": "unread_alarm"}, cls=attention.INTERRUPT,
                subject=f"unread:a{source}:1", source=source, at=attention._iso(night),
            )  # fmt: skip
        assert seq is not None and await attention.judge(on.db, seq, night) is rings
    assert "a new message of yours" in attention.LEVEL_WORDS["now"]


async def test_settings_shows_the_levels_and_switches(hub):  # noqa: F811
    c = await login(hub)
    assert "Four levels" in (await c.get("/dashboard/setup")).text
    said = await c.post("/dashboard/setup/alerts", data={"mode": "on"}, headers=HX)
    assert said.status_code == 200 and await attention.level_mode(hub.db) == "on"
    assert (await c.post("/dashboard/setup/alerts", data={"mode": "on"})).status_code == 403
    assert await attention.level_of(hub.db, "needs-you:none", datetime.now(UTC)) == "today"


async def test_the_list_says_what_each_alert_is_in_words(on):  # noqa: F811
    await item(on, attention.INTERRUPT, "input:1")
    page = (await (await login(on)).get("/dashboard/setup")).text
    assert "<b>question for you</b>" in page and "<b>input</b>" not in page


async def test_the_setting_sets_the_mode_and_the_page_still_wins(on, monkeypatch):  # noqa: F811
    assert await attention.level_mode(on.db) == "shadow"
    monkeypatch.setattr(attention, "LEVEL_DEFAULT", "on", raising=False)
    assert await attention.level_mode(on.db) == "on"
    await attention.set_level_mode(on.db, "off", "ayman", NOON)
    assert await attention.level_mode(on.db) == "off"

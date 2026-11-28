"""LAUNCH-ENV: `/v1/inbox/peek` carries the hub's HUB_PEEK_HOOK, which is what the plugin's hooks follow."""

import pytest

from hub.config import Settings
from tests.delivery.conftest import hub  # noqa: F401


def test_the_setting_is_read_from_hub_peek_hook_and_is_off_by_default(monkeypatch):
    monkeypatch.delenv("HUB_PEEK_HOOK", raising=False)
    assert Settings(_env_file=None).peek_hook is False  # type: ignore[call-arg]
    monkeypatch.setenv("HUB_PEEK_HOOK", "1")
    assert Settings(_env_file=None).peek_hook is True  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_peek_says_whether_the_hook_is_on(hub):  # noqa: F811
    token = await hub.make("w1")
    for on in (False, True):
        hub.app.state.settings.peek_hook = on
        r = await hub.client.get("/v1/inbox/peek", headers=hub.h(token))
        assert r.json() == {"for_me": 0, "from_ayman": 0, "unread": 0, "hook": int(on)}

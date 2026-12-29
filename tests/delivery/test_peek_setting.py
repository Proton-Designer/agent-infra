"""LAUNCH-ENV: `/v1/inbox/peek` carries the hub's HUB_PEEK_HOOK, which is what the plugin's hooks follow."""

import pytest

from hub.config import Settings
from hub.messages import forward
from hub.rules import service as rules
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
        assert r.json() == {"for_me": 0, "from_ayman": 0, "unread": 0, "hook": int(on), "quiet": 0}


@pytest.mark.asyncio
async def test_peek_says_quiet_under_the_rule_except_for_ayman(hub):  # noqa: F811
    token = await hub.make("w1")
    other = await hub.make("w2")

    async def peek() -> dict[str, int]:
        return (await hub.client.get("/v1/inbox/peek", headers=hub.h(token))).json()

    async def dm(sender: str) -> None:
        r = await hub.client.post("/v1/dm/w1/messages", headers=hub.h(sender), json={"body": "x"})
        assert r.status_code < 300, r.text

    rule = {"scope_kind": "agent", "scope_id": "w1", "rule_key": "quiet_hours_no_wakes"}
    await rules.add_rule(hub.db, "ayman", "default", {**rule, "value": True})
    assert (await peek())["quiet"] == 0  # nothing waits: nothing is held, nothing is owed
    await dm(other)
    got = await peek()
    assert got["for_me"] == 1 and got["quiet"] == 1
    assert await hub.db.fetchone("SELECT 1 FROM rule_quiet_agents WHERE agent_id='w1'")
    await dm(hub.admin)  # Ayman's own words get through
    got = await peek()
    assert got["from_ayman"] == 1 and got["quiet"] == 0


@pytest.mark.asyncio
async def test_what_peek_is_told_was_shown_comes_back_as_a_stub(hub):  # noqa: F811
    """NOTICE-NOISE-2: the hooks pass the pushed ids to peek; the agent's next unread read does not repeat their text."""
    token = await hub.make("w1")
    other = await hub.make("w2")
    body = "pushed already " * 10
    r = await hub.client.post("/v1/dm/w1/messages", headers=hub.h(other), json={"body": body})
    assert r.status_code < 300, r.text
    mid = r.json()["id"]
    await hub.client.get(f"/v1/inbox/peek?shown={mid}", headers=hub.h(token))
    [got] = (await hub.client.get("/v1/inbox", headers=hub.h(token))).json()["messages"]
    assert got["id"] == mid and got["content"].startswith("[already pushed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,reads",
    [
        ("GET", "/v1/inbox", True),  # nothing there: it asked
        ("GET", "/v1/inbox?since=0", True),
        ("GET", "/v1/inbox?nudge=true", False),  # a doorbell and a hook only count
        ("GET", "/v1/inbox/peek", False),
        ("GET", "/v1/rooms", False),
        ("POST", "/v1/inbox/read", True),
    ],
)
async def test_only_who_asks_for_messages_reads(hub, method, path, reads):  # noqa: F811
    """forward.has_read: what "nobody reads this address" rests on. A machine's supervisor calls the hub all day."""
    w1, w2 = await hub.make("w1"), await hub.make("w2")
    assert not await forward.has_read(hub.db, "w1")
    if method == "POST":
        r = await hub.client.post("/v1/dm/w1/messages", headers=hub.h(w2), json={"body": "x"})
        assert r.status_code < 300, r.text
    body = {"up_to_seq": 10**6} if method == "POST" else None
    r = await hub.client.request(method, path, headers=hub.h(w1), json=body)
    assert r.status_code < 300, r.text
    assert await forward.has_read(hub.db, "w1") is reads

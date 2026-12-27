"""RING-DM-NOW: a DM or an @mention to an agent that never reads live rings at once, seen recently or not."""

import pytest

from tests.delivery.test_wake import NTFY, ROUTINE_URL, SESSION, rig, seen  # noqa: F401
from tests.delivery.test_wake_github import WAKE as GITHUB
from tests.delivery.test_wake_github import gh  # noqa: F401  (fixture)

ROOM = "room-general"
ROUTINE = {"type": "routine", "target": {"url": ROUTINE_URL, "token_item": "routine-tok"}}
TMUX = {"type": "tmux", "target": {"session_id": SESSION}}


async def tried(rig, agent):  # noqa: F811
    """What the wake log says happened: the errors of the rows for `agent`."""
    return [(r["type"], r["error"]) for r in await rig.log(agent)]


async def hello(rig, how, wake, *, unread_path=False):  # noqa: F811
    """One message to `bob`, seen 30 s ago. `unread_path`: stored quietly, then looked at by wake_unread."""
    await rig.agent("bob", wake, tier="public" if wake is GITHUB else "local", machine="mini")
    room = await rig.dm("sender", "bob") if how == "dm" else ROOM
    await rig.set_notify(room, "bob", "all" if how == "chatter" else "mentions")
    await seen(rig, "bob")
    on_message = rig.d.on_message
    if unread_path:

        async def quiet(seq):
            return None

        rig.d.on_message = quiet
    await rig.say("sender", room, mentions=["bob"] if how == "mention" else None)
    if unread_path:
        rig.d.on_message = on_message
        assert await rig.d.wake_unread("bob")


@pytest.mark.parametrize("unread_path", [False, True])
@pytest.mark.parametrize("how", ["dm", "mention"])
async def test_a_github_comment_agent_is_rung_at_once(gh, how, unread_path):  # noqa: F811
    await hello(gh, how, GITHUB, unread_path=unread_path)
    assert len(gh.calls) == 1
    assert await tried(gh, "bob") == [("github_comment", None)]


@pytest.mark.parametrize("unread_path", [False, True])
@pytest.mark.parametrize("wake", [NTFY, ROUTINE], ids=["ntfy", "routine"])
async def test_the_other_never_live_types_are_tried_at_once_too(rig, wake, unread_path):  # noqa: F811
    await hello(rig, "dm", wake, unread_path=unread_path)
    assert [t for t, _ in await tried(rig, "bob")] == [wake["type"]]


@pytest.mark.parametrize("unread_path", [False, True])
async def test_room_chatter_is_still_held(gh, unread_path):  # noqa: F811
    await hello(gh, "chatter", GITHUB, unread_path=unread_path)
    assert gh.calls == []
    assert [e for _, e in await tried(gh, "bob")] == ["recently_seen"]
    gh.clock.advance(80)
    await gh.d.tick()
    assert len(gh.calls) == 1


@pytest.mark.parametrize("unread_path", [False, True])
@pytest.mark.parametrize("how", ["dm", "mention"])
async def test_a_tmux_agent_seen_recently_is_still_held(rig, how, unread_path):  # noqa: F811
    await hello(rig, how, TMUX, unread_path=unread_path)
    assert [e for _, e in await tried(rig, "bob")] == ["recently_seen"]


async def test_the_floor_between_rings_stays(gh):  # noqa: F811
    await hello(gh, "dm", GITHUB)
    gh.clock.advance(20)
    await seen(gh, "bob", 1)
    await gh.say("sender", await gh.dm("sender", "bob"))
    assert len(gh.calls) == 1  # held by the per-agent minimum interval, not rung twice

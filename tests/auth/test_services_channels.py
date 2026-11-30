"""Background services (hub/agents/services.py) join only the system channels they post in; AI agents join them all."""

from hub.agents import services


async def _rooms(hub, agent_id: str) -> set[str]:
    rows = await hub.db.fetchall(
        "SELECT r.name FROM members m JOIN rooms r ON r.id = m.room_id"
        " WHERE m.agent_id=? AND r.kind='channel' AND r.created_by='system'",
        (agent_id,),
    )
    return {r["name"] for r in rows}


async def test_services_stay_out_of_shared_channels(hub):
    await hub.make("brain-indexer")
    await hub.make("node-mini")
    await hub.make("selftest")
    await hub.make("some-agent")
    assert await _rooms(hub, "brain-indexer") == set()
    assert await _rooms(hub, "node-mini") == set()
    assert await _rooms(hub, "selftest") == {"#ops", "#selftest"}
    got = await _rooms(hub, "some-agent")
    assert {"#general", "#ops"} <= got
    assert not (
        {"#work-queue", "#announcements", "#selftest"} & got
    )  # archived (TASK-186) or hidden


def test_is_service():
    assert services.is_service("launcher-macbook") and services.is_service("system")
    assert not services.is_service("librarian") and not services.is_service("lead")


async def test_the_indexers_event_posts_are_refused_until_someone_adds_it(hub):
    """SELFCHECKS: wiring its hub token turns on no #ops alerts and no #brain-updates lines (which would wake the librarian)."""
    token = await hub.make("brain-indexer", scopes=["hub:read", "hub:send"])
    for room in ("%23ops", "%23brain-updates"):
        r = await hub.client.post(
            f"/v1/rooms/{room}/messages",
            headers=hub.h(token),
            json={"body": "indexer: 1 created", "kind": "status"},
        )
        assert r.status_code == 403, (room, r.text)

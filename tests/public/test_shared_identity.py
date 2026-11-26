# ruff: noqa: F811
"""TASK-222: the plain /mcp connector (shared by every chat on the account) never passes for a named /a/<slug> agent."""

from __future__ import annotations

import json

import pytest

from hub.auth.tokens import in_seconds, issue_token
from hub.db.util import now
from hub.messages.envelope import via_label
from hub.oauth import identity, service
from tests.delivery.conftest import hub  # noqa: F401

CLAUDE = service.CLAUDE_CLIENT_ID
MCP, SLOT = "https://x.example/mcp", "https://x.example/a/duet/mcp"


async def shape(hub, *clients: str):
    """The live shape of 11-23/24: one agent holding the plain grant AND the slot grant of claude.ai."""
    await hub.make("oauth-claude-ai-cb7f", "public")
    access: dict[str, str] = {}
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET kind='claude_app', display_name='Duet' WHERE id='oauth-claude-ai-cb7f'"
        )
        await c.execute(
            "INSERT INTO cloud_slots(slug, display_name, kind, agent_id, created_at) VALUES ('duet','Duet','claude_app','oauth-claude-ai-cb7f',?)",
            (now(),),
        )
        for client, slot in [*((cl, "") for cl in (clients or (CLAUDE,))), (CLAUDE, "duet")]:
            resource = SLOT if slot else MCP
            await c.execute(
                "INSERT INTO oauth_grants(client_id,slot,agent_id,client_name,created_at) VALUES (?,?,'oauth-claude-ai-cb7f','Claude',?)",
                (client, slot, now()),
            )
            tid, token = await issue_token(c, "oauth-claude-ai-cb7f", in_seconds(600))
            await c.execute("UPDATE tokens SET audience=? WHERE id=?", (resource, tid))
            access[slot or client] = tid
            await c.execute(
                "INSERT INTO oauth_refresh(id,hash,family,agent_id,client_id,resource,created_at,expires_at) VALUES (?,?,?, 'oauth-claude-ai-cb7f',?,?,?,?)",
                (
                    f"r-{client}-{slot}",
                    service._h(f"refresh-{client}-{slot}"),
                    f"f{slot}",
                    client,
                    resource,
                    now(),
                    in_seconds(600),
                ),
            )
    return access


async def owner_of(hub, table: str, where: str, *args):
    return (await hub.db.fetchone(f"SELECT agent_id FROM {table} WHERE {where}", args))["agent_id"]


@pytest.mark.asyncio
async def test_the_plain_connector_gets_its_own_identity_and_duet_keeps_hers_without_a_new_sign_in(
    hub,
):
    access = await shape(hub)
    [warn] = await identity.multiply_bound(hub.db)
    assert warn["mixed"] and warn["n"] == 2 and "/a/duet" in warn["addresses"]
    moved = await identity.split_shared(hub.db)
    assert moved == [
        {"from": "oauth-claude-ai-cb7f", "to": "oauth-claude-ai-chat", "client_id": CLAUDE}
    ]
    assert await owner_of(hub, "oauth_grants", "slot=''") == "oauth-claude-ai-chat"
    assert await owner_of(hub, "oauth_grants", "slot='duet'") == "oauth-claude-ai-cb7f"
    # the live access token of the plain connector is now attributed to the new identity; the slot's is not touched
    assert await owner_of(hub, "tokens", "id=?", access[CLAUDE]) == "oauth-claude-ai-chat"
    assert await owner_of(hub, "tokens", "id=?", access["duet"]) == "oauth-claude-ai-cb7f"
    # and its next refresh issues tokens for the new identity, with no new sign-in
    out = await service.refresh(
        hub.db,
        token=f"refresh-{CLAUDE}-",
        client_id=CLAUDE,
        resource=None,
        origin="https://x.example",
    )
    row = await hub.db.fetchone("SELECT agent_id, audience FROM tokens ORDER BY rowid DESC LIMIT 1")
    assert (
        out["access_token"] and row["agent_id"] == "oauth-claude-ai-chat" and row["audience"] == MCP
    )
    new = await hub.db.fetchone(
        "SELECT display_name, trust_tier, scopes FROM agents WHERE id='oauth-claude-ai-chat'"
    )
    assert (
        new["display_name"] == "Claude chat"
        and new["trust_tier"] == "public"
        and "deen" not in new["scopes"]
    )
    assert (
        await hub.db.fetchone("SELECT display_name FROM agents WHERE id='oauth-claude-ai-cb7f'")
    )["display_name"] == "Duet"
    assert await identity.split_shared(hub.db) == [] and await identity.multiply_bound(hub.db) == []
    labels = await identity.labels(hub.db)
    assert labels["oauth-claude-ai-chat"] == "claude.ai shared connector (any chat on the account)"
    assert labels["oauth-claude-ai-cb7f"] == "claude.ai /a/duet"


@pytest.mark.asyncio
async def test_two_slots_are_two_senders_and_the_envelope_says_which_connector(hub):
    await shape(hub)
    peer = await hub.make("w1")
    chat_dm = {"body": "hello"}
    before = via_label(CLAUDE, ",duet")
    assert "AND the shared connector" in before  # while it is shared, every message says so
    await identity.split_shared(hub.db)
    tokens = {}
    async with hub.db.write() as c:
        for aid in ("oauth-claude-ai-cb7f", "oauth-claude-ai-chat"):
            _, tokens[aid] = await issue_token(c, aid, in_seconds(600))
        await c.execute("UPDATE agents SET contact_policy='open' WHERE id='w1'")
    for token in tokens.values():
        assert (
            await hub.client.post("/v1/dm/w1/messages", headers=hub.h(token), json=chat_dm)
        ).status_code == 201
    got = (await hub.client.get("/v1/inbox?wait=0&limit=10", headers=hub.h(peer))).json()[
        "messages"
    ]
    senders = {m["from"]["id"]: m["from"].get("via") for m in got}
    assert senders == {
        "oauth-claude-ai-cb7f": "claude.ai /a/duet",
        "oauth-claude-ai-chat": "claude.ai shared connector (any chat on the account)",
    }
    r = await hub.client.post("/v1/dm/w1/messages", headers=hub.h(hub.admin), json=chat_dm)
    assert r.status_code == 201
    mine = (await hub.client.get("/v1/inbox?wait=0&limit=10", headers=hub.h(peer))).json()[
        "messages"
    ]
    assert all("via" not in m["from"] for m in mine if m["from"]["id"] == "ayman")


def test_the_compact_format_keeps_the_connector_label() -> None:
    from hub.mcp import compact

    env = {
        "seq": 1,
        "id": "m1",
        "room": "dm:a:b",
        "content": "hi",
        "from": {"id": "oauth-claude-ai-chat", "via": via_label(CLAUDE, "")},
    }
    head = compact.render(env).split("\n")[0]
    assert " via:claude.ai-shared-connector" in head and head.index("via:") < head.index("id:m1")
    assert "via:" not in compact.render({**env, "from": {"id": "w1"}}).split("\n")[0]


@pytest.mark.asyncio
async def test_with_two_plain_clients_their_access_tokens_end_and_refresh_chains_follow_their_client(
    hub,
):
    other = "https://other.example/client.json"
    access = await shape(hub, CLAUDE, other)
    moved = {m["client_id"]: m["to"] for m in await identity.split_shared(hub.db)}
    assert moved[CLAUDE] == "oauth-claude-ai-chat" and moved[other].startswith(
        "oauth-other-example-"
    )
    for client, to in moved.items():
        assert await owner_of(hub, "oauth_refresh", "client_id=? AND resource=?", client, MCP) == to
        row = await hub.db.fetchone("SELECT revoked_at FROM tokens WHERE id=?", (access[client],))
        assert row[
            "revoked_at"
        ]  # access tokens do not name their client: ended rather than guessed


@pytest.mark.asyncio
async def test_nothing_moves_unless_it_is_switched_on_and_a_failure_never_breaks_a_sign_in(
    hub, monkeypatch
):
    await shape(hub)
    await identity.enforce(hub.db, False)
    assert await owner_of(hub, "oauth_grants", "slot=''") == "oauth-claude-ai-cb7f"

    async def boom(db):
        raise RuntimeError("no")

    monkeypatch.setattr(identity, "split_shared", boom)
    await identity.enforce(hub.db, True)  # logged, not raised
    monkeypatch.undo()
    await identity.enforce(hub.db, True)
    assert await owner_of(hub, "oauth_grants", "slot=''") == "oauth-claude-ai-chat"
    audit = await hub.db.fetchone("SELECT detail FROM audit_log WHERE action='oauth.split_shared'")
    assert json.loads(audit["detail"])["to"] == "oauth-claude-ai-chat"


async def scopes_of(hub, agent_id: str) -> list[str]:
    row = await hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (agent_id,))
    return json.loads(row["scopes"])


@pytest.mark.asyncio
async def test_the_split_never_widens_a_narrowed_identity(hub):
    """eng3 review M1: the owner narrowed the shared identity; the plain connector must not come out with the defaults."""
    access = await shape(hub)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET scopes=?, contact_policy='block_all' WHERE id='oauth-claude-ai-cb7f'",
            (json.dumps(["hub:read"]),),
        )
    await identity.split_shared(hub.db)
    assert await owner_of(hub, "tokens", "id=?", access[CLAUDE]) == "oauth-claude-ai-chat"
    assert await scopes_of(hub, "oauth-claude-ai-chat") == ["hub:read"]
    row = await hub.db.fetchone("SELECT contact_policy FROM agents WHERE id='oauth-claude-ai-chat'")
    assert row["contact_policy"] == "block_all"


@pytest.mark.asyncio
async def test_an_existing_chat_identity_is_narrowed_to_what_the_old_one_holds(hub):
    await shape(hub)
    await hub.make("oauth-claude-ai-chat", "public", scopes=["hub:read", "hub:send"])
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE agents SET scopes=? WHERE id='oauth-claude-ai-cb7f'",
            (json.dumps(["hub:read", "hub:tasks"]),),
        )
    await identity.split_shared(hub.db)
    assert await scopes_of(hub, "oauth-claude-ai-chat") == ["hub:read"]


@pytest.mark.asyncio
async def test_a_message_keeps_the_label_it_had_when_it_was_sent(hub):
    """eng3 review S1: the split must not credit shared-connector messages to the named address."""
    await shape(hub)
    peer = await hub.make("w1")
    async with hub.db.write() as c:
        _, token = await issue_token(c, "oauth-claude-ai-cb7f", in_seconds(600))
        await c.execute("UPDATE agents SET contact_policy='open' WHERE id='w1'")
    r = await hub.client.post("/v1/dm/w1/messages", headers=hub.h(token), json={"body": "old"})
    assert r.status_code == 201, r.text
    await identity.split_shared(hub.db)
    r = await hub.client.post("/v1/dm/w1/messages", headers=hub.h(token), json={"body": "new"})
    assert r.status_code == 201, r.text
    got = (await hub.client.get("/v1/inbox?wait=0&limit=10", headers=hub.h(peer))).json()
    vias = {m["content"]: m["from"].get("via") for m in got["messages"]}
    assert vias["old"] == "claude.ai /a/duet AND the shared connector"
    assert vias["new"] == "claude.ai /a/duet"

"""SEND-ONLY-FORWARD: the Agents drawer says who reads an address; only Ayman's own console session changes it."""

from pathlib import Path

from hub.db import migrate
from hub.messages import forward
from tests.console.test_console import login

HX = {"HX-Request": "true"}


async def test_the_owner_sets_the_reader_from_the_agents_drawer(hub):
    await hub.make("voice1")
    await hub.make("worker1")
    c = await login(hub)
    url = "/dashboard/agents/voice1/inbox"
    assert (await c.post(url, data={"inbox_to": "worker1"})).status_code == 403  # no HX header
    r = await c.post(url, data={"inbox_to": "worker1"}, headers=HX)
    assert (
        r.status_code == 200 and 'data-qa="drawer-inbox"' in r.text and 'value="worker1"' in r.text
    )
    assert await forward.settings(hub.db, "voice1") == {"inbox_to": "worker1", "send_only": False}
    r = await c.post(url, data={"inbox_to": "voice1"}, headers=HX)
    assert r.status_code == 200 and "another live agent" in r.text
    await c.post(url, data={"inbox_to": "", "send_only": "1"}, headers=HX)
    assert await forward.settings(hub.db, "voice1") == {"inbox_to": "", "send_only": True}


async def test_searching_jarvis_finds_the_reader_first_and_says_where_the_others_messages_go(hub):
    await hub.make("jarvis-mini")
    await hub.make("jarvis-orch")
    async with hub.db.write() as w:
        await w.execute(
            "UPDATE agents SET display_name='Jarvis orchestrator' WHERE id='jarvis-orch'"
        )
        await w.execute(
            "UPDATE agents SET display_name='Jarvis (voice, send-only)' WHERE id='jarvis-mini'"
        )
    await forward.set_inbox(hub.db, "ayman", "jarvis-mini", "jarvis-orch", False)
    c = await login(hub)
    for path in ("/dashboard/dm", "/dashboard/agents"):
        page = (await c.get(path)).text
        assert "send-only: messages go to jarvis-orch" in page, path
        key = "data-q=" if path == "/dashboard/dm" else "data-name="
        found = [x.split('"')[1] for x in page.split(key)[1:] if "jarvis" in x.split('"')[1]]
        assert len(found) == 2 and "orchestrator" in found[0], (path, found)


async def test_the_migration_renames_the_voice_identity(hub):
    await hub.make("jarvis-mini")
    sql = (Path(migrate.__file__).parent / "migrations/068_send_only_forward.sql").read_text()
    async with hub.db.write() as w:
        await w.execute(sql[sql.index("UPDATE agents SET display_name") :].rstrip().rstrip(";"))
    row = await hub.db.fetchone("SELECT display_name FROM agents WHERE id='jarvis-mini'")
    assert row is not None and row["display_name"] == "Jarvis (voice, send-only)"

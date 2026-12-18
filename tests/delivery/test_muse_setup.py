"""MUSE-HUB: the halford setup script: agent shape, rooms, token written once to a mode-600 file and never printed or logged."""

import json
import stat

import pytest

from hub.agents import muse, service
from hub.delivery.wake import WakePolicy

POLICY = WakePolicy(
    http_hosts=frozenset({"muse.example.com"}), secret_items=frozenset({"muse-halford"})
)
URL = "https://muse.example.com/hook"


def _token(path):
    return path.read_text().split("Bearer ")[1].split("`")[0]


async def _rooms(hub):
    async with hub.db.write() as c:
        for name in ("spectre-desk", "agents-direct"):
            await c.execute(
                "INSERT INTO rooms(id,name,kind,created_by,created_at,post_policy,invite_policy)"
                " VALUES (?,?,'channel','system','t','all','admins')", (f"r-{name}", name),
            )  # fmt: skip


async def test_creates_halford_joins_rooms_and_writes_the_token_once(hub, tmp_path):
    await _rooms(hub)
    out = tmp_path / "Muse.md"
    rep = await muse.setup(
        hub.db, out=out, webhook_url=URL, token_item="muse-halford", policy=POLICY
    )
    assert (
        rep["created"]
        and rep["token_written"]
        and rep["rooms"] == ["spectre-desk", "agents-direct"]
    )
    row = await hub.db.fetchone("SELECT * FROM agents WHERE id='halford'")
    assert (row["kind"], row["trust_tier"], row["contact_policy"], row["display_name"]) == (
        "meta_muse", "external", "contacts_only", "Halford (Meta Muse)",
    )  # fmt: skip
    assert json.loads(row["scopes"]) == ["hub:read", "hub:send"]
    assert json.loads(row["wake"])["type"] == "webhook"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "https://mini.tail497910.ts.net/mcp" in out.read_text()
    token = _token(out)
    assert len(token) > 20 and token not in json.dumps(rep)
    members = {
        r["room_id"]
        for r in await hub.db.fetchall("SELECT room_id FROM members WHERE agent_id='halford'")
    }
    assert {"r-spectre-desk", "r-agents-direct"} <= members


async def test_a_second_run_keeps_the_token_and_the_file(hub, tmp_path):
    await _rooms(hub)
    out = tmp_path / "Muse.md"
    await muse.setup(hub.db, out=out)
    before = out.read_text()
    rep = await muse.setup(hub.db, out=out)
    assert not rep["created"] and not rep["token_written"] and out.read_text() == before


async def test_rotate_writes_a_new_token(hub, tmp_path):
    out = tmp_path / "Muse.md"
    await muse.setup(hub.db, out=out)
    old = _token(out)
    rep = await muse.setup(hub.db, out=out, rotate=True)
    assert rep["token_written"] and _token(out) != old
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


async def test_missing_rooms_are_reported_not_invented(hub, tmp_path):
    rep = await muse.setup(hub.db, out=tmp_path / "m.md")
    assert rep["rooms"] == [] and rep["rooms_missing"] == ["spectre-desk", "agents-direct"]


async def test_webhook_args_come_as_a_pair_and_must_be_on_the_allowlists(hub, tmp_path):
    with pytest.raises(service.AgentError):
        await muse.setup(hub.db, out=tmp_path / "m.md", webhook_url=URL)
    with pytest.raises(service.AgentError):  # host not on the list: nothing is created
        await muse.setup(
            hub.db,
            out=tmp_path / "m.md",
            webhook_url=URL,
            token_item="muse-halford",
            policy=WakePolicy(),
        )
    assert await hub.db.fetchone("SELECT 1 FROM agents WHERE id='halford'") is None
    assert not (tmp_path / "m.md").exists()

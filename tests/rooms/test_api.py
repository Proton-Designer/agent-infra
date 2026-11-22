import pytest

from tests.hubtest import as_, hub


async def _mk(c, who, **body):
    r = await c.post("/v1/rooms", json=body, headers=as_(who))
    return r


async def test_create_list_invite_remove_leave(tmp_path):
    async with hub(tmp_path) as (c, db):
        r = await _mk(c, "alice", name="proj", kind="group", members=["bob"])
        assert r.status_code == 201
        rid = r.json()["id"]
        # unknown member rejected
        assert (await _mk(c, "alice", name="x", members=["ghost"])).status_code == 404
        # duplicate name
        assert (await _mk(c, "bob", name="proj")).status_code == 409
        # bob (member) invites carol (invite_policy=members default)
        r = await c.post(
            f"/v1/rooms/{rid}/members", json={"agent_ids": ["carol"]}, headers=as_("bob")
        )
        assert r.status_code == 200
        # non-member can't invite
        r = await c.post(
            f"/v1/rooms/{rid}/members", json={"agent_ids": ["pub"]}, headers=as_("shy")
        )
        assert r.status_code == 403
        # public tier can't invite even as member
        await c.post(f"/v1/rooms/{rid}/members", json={"agent_ids": ["pub"]}, headers=as_("alice"))
        r = await c.post(
            f"/v1/rooms/{rid}/members", json={"agent_ids": ["shy"]}, headers=as_("pub")
        )
        assert r.status_code == 403
        # bob (member) can't remove carol; alice (owner) can
        assert (
            await c.delete(f"/v1/rooms/{rid}/members/carol", headers=as_("bob"))
        ).status_code == 403
        assert (
            await c.delete(f"/v1/rooms/{rid}/members/carol", headers=as_("alice"))
        ).status_code == 204
        # only ayman removes the owner
        assert (
            await c.delete(f"/v1/rooms/{rid}/members/alice", headers=as_("alice"))
        ).status_code == 403
        assert (
            await c.delete(f"/v1/rooms/{rid}/members/alice", headers=as_("ayman"))
        ).status_code == 204
        # leave
        assert (await c.post(f"/v1/rooms/{rid}/leave", headers=as_("bob"))).status_code == 204
        assert (await c.post(f"/v1/rooms/{rid}/leave", headers=as_("bob"))).status_code == 404
        # list: includes seeded public channels
        names = {x["name"] for x in (await c.get("/v1/rooms", headers=as_("bob"))).json()["rooms"]}
        assert {"#general", "#announcements"} <= names and "proj" not in names


async def test_scope_required_and_audit(tmp_path):
    async with hub(tmp_path) as (c, db):
        r = await _mk(c, "ro", name="nope")
        assert r.status_code == 403
        row = await db.fetchone("SELECT detail FROM audit_log WHERE action='room.create'")
        assert row is not None and '"ok": false' in row["detail"]


async def test_permanent_agent_cannot_leave_system_room(tmp_path):
    async with hub(tmp_path) as (c, _):
        assert (
            await c.post("/v1/rooms/%23general/leave", headers=as_("spectre"))
        ).status_code == 403
        assert (await c.post("/v1/rooms/%23general/leave", headers=as_("alice"))).status_code == 204


async def test_dm_room_deterministic_and_closed(tmp_path):
    async with hub(tmp_path) as (c, db):
        r1 = await c.post("/v1/dm/bob/messages", json={"body": "hi"}, headers=as_("alice"))
        r2 = await c.post("/v1/dm/alice/messages", json={"body": "yo"}, headers=as_("bob"))
        assert r1.status_code == r2.status_code == 201
        assert r1.json()["room_id"] == r2.json()["room_id"] == "dm:alice:bob"
        rid = "dm:alice:bob"
        # no extra members
        r = await c.post(
            f"/v1/rooms/{rid}/members", json={"agent_ids": ["carol"]}, headers=as_("alice")
        )
        assert r.status_code == 403
        assert (await c.post(f"/v1/rooms/{rid}/leave", headers=as_("alice"))).status_code == 403
        n = await db.fetchone("SELECT COUNT(*) n FROM members WHERE room_id=?", (rid,))
        assert n is not None and n["n"] == 2
        # outsider can't read
        assert (await c.get(f"/v1/rooms/{rid}/messages", headers=as_("carol"))).status_code == 403


@pytest.mark.parametrize(
    "sender,target,status",
    [
        ("alice", "spectre", 403),  # contacts_only, never contacted
        ("ayman", "spectre", 201),  # owner always
        ("alice", "shy", 403),  # block_all
        ("pub", "bob", 201),  # public -> local ok
        ("pub", "spectre", 403),  # public -> external not allowed
        ("alice", "alice", 422),
        ("alice", "ghost", 404),
    ],
)
async def test_contact_policy(tmp_path, sender, target, status):
    async with hub(tmp_path) as (c, _):
        r = await c.post(f"/v1/dm/{target}/messages", json={"body": "hi"}, headers=as_(sender))
        assert r.status_code == status


async def test_contacts_only_after_owner_writes_first_and_external_cannot_open_dms(tmp_path):
    async with hub(tmp_path) as (c, _):
        # external tier can't open a DM, even to an open agent
        r = await c.post("/v1/dm/alice/messages", json={"body": "hi"}, headers=as_("spectre"))
        assert r.status_code == 403
        # ayman opens the DM; spectre may then continue it, and alice may reply
        assert (
            await c.post("/v1/dm/spectre/messages", json={"body": "hi"}, headers=as_("ayman"))
        ).status_code == 201
        assert (
            await c.post("/v1/dm/ayman/messages", json={"body": "re"}, headers=as_("spectre"))
        ).status_code == 201
        assert (
            await c.post("/v1/dm/spectre/messages", json={"body": "x"}, headers=as_("alice"))
        ).status_code == 403


async def test_contact_policy_applies_to_room_membership(tmp_path):
    async with hub(tmp_path) as (c, db):
        # create_room / invite can't pull block_all or contacts_only agents in
        assert (await _mk(c, "alice", name="a", members=["shy"])).status_code == 403
        assert (await _mk(c, "alice", name="b", members=["spectre"])).status_code == 403
        rid = (await _mk(c, "alice", name="c", members=["bob"])).json()["id"]
        for target in ("shy", "spectre"):
            r = await c.post(
                f"/v1/rooms/{rid}/members", json={"agent_ids": [target]}, headers=as_("alice")
            )
            assert r.status_code == 403, target
        # the owner is exempt
        assert (await _mk(c, "ayman", name="d", members=["shy", "spectre"])).status_code == 201
        # contacts_only is satisfied by a shared non-system room (system channels don't count)
        shared = (await _mk(c, "ayman", name="e", members=["alice", "spectre"])).json()["id"]
        r = await c.post(
            f"/v1/rooms/{rid}/members", json={"agent_ids": ["spectre"]}, headers=as_("alice")
        )
        assert r.status_code == 200 and shared
        assert any(
            r["action"] == "room.invite" and '"ok": false' in r["detail"]
            for r in await db.fetchall("SELECT action, detail FROM audit_log")
        )


async def test_new_members_start_with_cursor_at_now(tmp_path):
    """Invited agents (and auto-joined ones) don't see the room's old history as unread."""
    async with hub(tmp_path) as (c, db):
        rid = (await _mk(c, "alice", name="old", members=["bob"])).json()["id"]
        for i in range(3):
            await c.post(f"/v1/rooms/{rid}/messages", json={"body": f"m{i}"}, headers=as_("alice"))
        mx = await db.fetchone("SELECT MAX(seq) m FROM messages")
        assert mx is not None
        top = mx["m"]
        await c.post(
            f"/v1/rooms/{rid}/members", json={"agent_ids": ["carol"]}, headers=as_("alice")
        )
        row = await db.fetchone(
            "SELECT last_read_seq FROM members WHERE room_id=? AND agent_id='carol'", (rid,)
        )
        assert row is not None and row["last_read_seq"] == top
        rooms = {
            r["id"]: r for r in (await c.get("/v1/rooms", headers=as_("carol"))).json()["rooms"]
        }
        assert rooms[rid]["unread"] == 0
        # existing member keeps their cursor (history unread for bob)
        assert {r["id"]: r for r in (await c.get("/v1/rooms", headers=as_("bob"))).json()["rooms"]}[
            rid
        ]["unread"] == 3

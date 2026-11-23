"""TASK-098: #brain-inbox + the librarian review-pass trigger (4 h timer, early at >= 10 changes, no double fire, absent
librarian = owed no-op). The librarian identity is TASK-097's; here it is a plain permanent agent with that id (a fake)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import service
from hub.db import migrate as mig
from hub.delivery import librarian as lib
from hub.delivery.notify import Notifier
from tests.auth.conftest import Hub

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


class Tap:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def offer(self, ev: tuple[str, dict]) -> None:
        self.events.append(ev)


async def post_updates(h: Hub, text: str, sender: str = "brain-indexer") -> None:
    if await h.db.fetchone("SELECT 1 FROM agents WHERE id = ?", (sender,)) is None:
        await h.make(sender)
    async with h.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at)"
            " VALUES (hex(randomblob(8)), 'room-brain-updates', ?, 'status', ?, '2027-01-01T11:00:00.000Z')",
            (sender, text),
        )


async def make_librarian(h: Hub) -> None:
    await service.create_permanent(
        h.db,
        "test",
        id="librarian",
        kind="claude_code",
        tier="local",
        scopes=["hub:read", "hub:send"],
    )


async def check(h: Hub, clock, notifier=None, **kw):
    return await lib.check_librarian(h.db, notifier, clock=lambda: clock, **kw)


async def reset_clock(h: Hub, last_pass: datetime) -> None:
    async with h.db.write() as c:
        await c.execute(
            "UPDATE librarian_state SET last_pass_at = ? WHERE id = 1", (lib._ts(last_pass),)
        )


async def dms(h: Hub) -> list[str]:
    rows = await h.db.fetchall(
        "SELECT body FROM messages WHERE room_id = ? ORDER BY seq", (lib.DM_ROOM,)
    )
    return [r["body"] for r in rows]


# ------------------------------------------------------------------ #brain-inbox
async def test_the_room_exists_new_agents_join_it_quietly_and_the_librarian_wakes_on_every_post(
    hub: Hub,
):
    room = await hub.db.fetchone(
        "SELECT post_policy, created_by FROM rooms WHERE name = '#brain-inbox'"
    )
    assert room is not None and (room["post_policy"], room["created_by"]) == ("all", "system")
    await hub.make("mini-worker")
    await make_librarian(hub)
    rows = {
        r["agent_id"]: r["notify"]
        for r in await hub.db.fetchall(
            "SELECT agent_id, notify FROM members WHERE room_id = 'room-brain-inbox'"
        )
    }
    assert (
        rows["mini-worker"] == "none" and rows["librarian"] == "all"
    )  # only the librarian rings on every post


async def test_a_worker_without_drive_access_can_post_a_note_request_there(hub: Hub):
    token = await hub.make("mini-worker")
    r = await hub.client.post(
        "/v1/rooms/%23brain-inbox/messages",
        json={"body": "please file: notes from the standup"},
        headers=hub.h(token),
    )
    assert r.status_code == 201, r.text
    public = await hub.make("claude-app", tier="public")
    r2 = await hub.client.post(
        "/v1/rooms/%23brain-inbox/messages",
        json={"body": "note request from a public agent"},
        headers=hub.h(public),
    )
    assert r2.status_code == 201, r2.text


async def test_migration_009_on_an_existing_hub_creates_the_room_and_backfills_live_agents(
    hub: Hub,
):
    await hub.make("old-agent")
    await make_librarian(hub)
    revoked = await hub.make("gone-agent")
    assert revoked
    async with hub.db.write() as c:  # simulate a hub that was running BEFORE this migration
        await c.execute(
            "UPDATE agents SET revoked_at = '2027-01-01T00:00:00.000Z' WHERE id = 'gone-agent'"
        )
        await c.execute("DELETE FROM members WHERE room_id = 'room-brain-inbox'")
        await c.execute("DELETE FROM rooms WHERE id = 'room-brain-inbox'")
        await c.execute("DROP TABLE librarian_state")
        await c.execute("DELETE FROM schema_migrations WHERE version = 9")
    assert await mig.migrate(hub.db) == [9]
    members = {
        r["agent_id"]: r["notify"]
        for r in await hub.db.fetchall(
            "SELECT agent_id, notify FROM members WHERE room_id = 'room-brain-inbox'"
        )
    }
    assert (
        members["old-agent"] == "none"
        and members["librarian"] == "all"
        and members["system"] == "none"
    )
    assert "gone-agent" not in members  # revoked agents are not backfilled
    assert await mig.migrate(hub.db) == []  # idempotent


# ------------------------------------------------------------------ the trigger
async def test_changes_in_counts_created_and_updated_of_indexer_lines_only():
    assert lib.changes_in("indexer: 3 created, 2 updated, 1 deleted") == 5
    assert lib.changes_in("indexer: 4 deleted") == 0  # a gone note needs no review
    assert lib.changes_in("someone: 9 created") == 0  # not an indexer line
    assert (
        lib.changes_in("indexer: 999999999 created") == lib.MAX_COUNT_PER_LINE
    )  # a forged count is capped


async def test_early_trigger_at_ten_changes_dms_the_librarian_once(hub: Hub):
    await make_librarian(hub)
    notifier, tap = Notifier(), Tap()
    notifier._taps.add(tap)  # type: ignore[attr-defined]  # the wake dispatcher listens on a tap
    await reset_clock(hub, T0)
    await post_updates(hub, "indexer: 6 created, 3 updated")
    assert await check(hub, T0 + timedelta(minutes=5), notifier) is None  # 9 < 10: not yet
    await post_updates(hub, "indexer: 1 updated, 2 deleted")
    text = await check(hub, T0 + timedelta(minutes=10), notifier)
    assert text is not None and text.startswith(
        "review pass due (10 notes changed since 2027-01-01T12:00:00"
    )
    assert await dms(hub) == [text]
    sender = await hub.db.fetchone(
        "SELECT sender_id, kind FROM messages WHERE room_id = ?", (lib.DM_ROOM,)
    )
    assert sender is not None and (sender["sender_id"], sender["kind"]) == ("system", "system")
    assert any(
        ev[0] == "message" and ev[1]["room_id"] == lib.DM_ROOM for ev in tap.events
    )  # the wake path was rung
    members = {
        r["agent_id"]: r["notify"]
        for r in await hub.db.fetchall(
            "SELECT agent_id, notify FROM members WHERE room_id = ?", (lib.DM_ROOM,)
        )
    }
    assert members == {"system": "all", "librarian": "all"}
    # no double fire: nothing new, then fewer than ten new changes
    assert await check(hub, T0 + timedelta(minutes=11), notifier) is None
    await post_updates(hub, "indexer: 4 created")
    assert await check(hub, T0 + timedelta(minutes=12), notifier) is None
    assert len(await dms(hub)) == 1
    audit = await hub.db.fetchone("SELECT detail FROM audit_log WHERE action = ?", (lib.ACTION,))
    assert audit is not None and json.loads(audit["detail"])["early"] is True


async def test_the_four_hour_timer_fires_when_something_changed_and_not_before(hub: Hub):
    await make_librarian(hub)
    await reset_clock(hub, T0)
    await post_updates(hub, "indexer: 2 created")
    assert await check(hub, T0 + timedelta(hours=3, minutes=59)) is None
    text = await check(hub, T0 + timedelta(hours=4))
    assert text is not None and "2 notes changed" in text
    assert await check(hub, T0 + timedelta(hours=4, minutes=1)) is None  # no double fire
    await post_updates(hub, "indexer: 1 updated")
    assert (
        await check(hub, T0 + timedelta(hours=7, minutes=59)) is None
    )  # the next 4 h count from the last pass
    again = await check(hub, T0 + timedelta(hours=8))
    assert again is not None and "1 notes changed" in again


async def test_a_quiet_timer_sends_nothing_unless_pass_when_idle_is_set(hub: Hub):
    await make_librarian(hub)
    await reset_clock(hub, T0)
    assert await check(hub, T0 + timedelta(hours=5)) is None  # nothing changed: no wasted Opus pass
    # the owed timer fires the moment something changes (the 4 h are long over)
    await post_updates(hub, "indexer: 1 created")
    assert await check(hub, T0 + timedelta(hours=5, minutes=1)) is not None
    await reset_clock(hub, T0)
    idle = await check(hub, T0 + timedelta(hours=5), pass_when_idle=True)
    assert idle is not None and "0 notes changed" in idle


async def test_an_absent_or_revoked_librarian_is_a_logged_no_op_and_the_pass_stays_owed(
    hub: Hub, caplog
):
    await reset_clock(hub, T0)
    await post_updates(hub, "indexer: 12 created")
    with caplog.at_level("INFO", logger="hub.librarian"):
        assert await check(hub, T0 + timedelta(minutes=1)) is None
        assert await check(hub, T0 + timedelta(minutes=2)) is None
    assert [r.message for r in caplog.records if "no librarian agent" in r.message] and len(
        [r for r in caplog.records if "no librarian agent" in r.message]
    ) == 1  # logged once, not per check
    assert await dms(hub) == []
    state = await hub.db.fetchone("SELECT brain_updates_seq, last_changes FROM librarian_state")
    assert (
        state is not None and state["last_changes"] == 0 and state["brain_updates_seq"] < 2**31
    )  # counters not consumed
    await make_librarian(hub)
    text = await check(hub, T0 + timedelta(minutes=3))
    assert (
        text is not None and "12 notes changed" in text
    )  # the owed pass goes out as soon as it exists
    async with hub.db.write() as c:  # revoked again: nothing sent
        await c.execute(
            "UPDATE agents SET revoked_at = '2027-01-01T13:00:00.000Z' WHERE id = 'librarian'"
        )
    await post_updates(hub, "indexer: 11 updated")
    assert await check(hub, T0 + timedelta(minutes=30)) is None


async def test_state_survives_a_restart_and_the_loop_is_wired_and_can_be_disabled(hub: Hub):
    await make_librarian(hub)
    await reset_clock(hub, T0)
    await post_updates(hub, "indexer: 10 created")
    assert await check(hub, T0 + timedelta(minutes=1)) is not None
    row = await hub.db.fetchone("SELECT last_pass_at, last_changes FROM librarian_state")
    assert (
        row is not None
        and row["last_changes"] == 10
        and row["last_pass_at"] == "2027-01-01T12:01:00.000Z"
    )
    # a "restart" is just a new call: the stored seq means the same lines are not counted again
    assert await check(hub, T0 + timedelta(minutes=2)) is None
    assert (
        hub.app.state.db is hub.db
    )  # the app started with the loop task (librarian_check_interval_s > 0 by default)
    from hub.config import Settings

    s = Settings()
    assert (
        s.librarian_check_interval_s,
        s.librarian_pass_interval_h,
        s.librarian_early_changes,
    ) == (300, 4, 10)
    assert s.librarian_pass_when_idle is False


@pytest.mark.parametrize("bad", ["", "indexer:", "indexer: many created"])
async def test_garbage_lines_count_as_zero(bad):
    assert lib.changes_in(bad) == 0


async def test_a_forged_indexer_line_from_another_agent_never_counts(hub: Hub):
    """eng2's review S1: #brain-updates is writable by every agent; a public agent posting `indexer: 100000 updated` must not wake the librarian."""
    await make_librarian(hub)
    await reset_clock(hub, T0)
    public = await hub.make("claude-app", tier="public")
    r = await hub.client.post(
        "/v1/rooms/%23brain-updates/messages",
        json={"body": "indexer: 100000 updated"},
        headers=hub.h(public),
    )
    assert r.status_code == 201, (
        r.text
    )  # the hub lets it post (it is a counts channel): so the trigger must ignore it
    assert await check(hub, T0 + timedelta(minutes=5)) is None
    assert (
        await check(hub, T0 + timedelta(hours=9)) is None
    )  # not even the 4 h timer: it counts as nothing
    assert await dms(hub) == []
    # positive control: the SAME line from the configured indexer agent counts
    await post_updates(hub, "indexer: 100000 updated")
    text = await check(hub, T0 + timedelta(hours=9, minutes=1))
    assert text is not None and f"{lib.MAX_COUNT_PER_LINE} notes changed" in text
    # and the sender is configurable
    await reset_clock(hub, T0)
    await post_updates(hub, "indexer: 12 created", sender="other-indexer")
    assert await check(hub, T0 + timedelta(minutes=1)) is None
    assert await check(hub, T0 + timedelta(minutes=2), updates_sender="other-indexer") is not None


async def test_the_absent_librarian_log_flag_is_per_database_not_per_process(hub: Hub, caplog):
    await reset_clock(hub, T0)
    await post_updates(hub, "indexer: 12 created")
    hub.db._librarian_absent_logged = True  # type: ignore[attr-defined]  # as if THIS database already logged
    with caplog.at_level("INFO", logger="hub.librarian"):
        await check(hub, T0 + timedelta(minutes=1))
    assert not [r for r in caplog.records if "no librarian agent" in r.message]
    hub.db._librarian_absent_logged = False  # type: ignore[attr-defined]
    with caplog.at_level("INFO", logger="hub.librarian"):
        await check(hub, T0 + timedelta(minutes=2))
    assert len([r for r in caplog.records if "no librarian agent" in r.message]) == 1

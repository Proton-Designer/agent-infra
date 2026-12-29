# ruff: noqa: F811
"""READ-THEN-ACT: what is decided on a value is decided in the write that acts on it. Each of these runs two callers at the same
moment (tests/at_once.py); most did the thing twice, lost one of two changes, or acted on what was no longer so."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from fastapi import UploadFile

import hub.app  # noqa: F401  (first: the delivery and MCP modules import each other)
from hub.agents import brain_defaults
from hub.auth import rotation
from hub.auth.deps import AuthContext
from hub.console import retention
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import inbox, ladder, librarian, plan, quota, reaper
from hub.delivery.presence import Presence
from hub.facts import watch
from hub.gates import admissions, recorder
from hub.gates import service as gates
from hub.machines import service as machines
from hub.machines import vitals
from hub.mcp import tool_lists
from hub.messages import attachments, attention, roles
from hub.os import pin
from hub.rules import hygiene
from hub.rules import service as rules
from tests.at_once import at_once
from tests.delivery.conftest import add_message, hub  # noqa: F401

OWNER_ROOM = "dm:ayman:system"


async def alerts(hub, room: str = OWNER_ROOM) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT data FROM messages WHERE room_id=? AND sender_id='system' ORDER BY seq", (room,)
    )
    return [str(json.loads(r["data"] or "{}").get("alert")) for r in rows]


async def put(hub, sql: str, *args: Any) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def one(hub, sql: str, *args: Any) -> Any:
    row = await hub.db.fetchone(sql, args)
    return None if row is None else row[0]


def ago(**kw: float) -> str:
    return (datetime.now(UTC) - timedelta(**kw)).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # fmt: skip


# ----- limits: two that each have the last place
async def test_guesses_at_the_pin_at_the_same_moment_do_not_pass_the_lock_together(hub):
    await pin.set_pin(hub.db, "482913")
    got = await at_once(hub.db, *(pin.check(hub.db, "1.2.3.4", f"{n:06d}") for n in range(12)))
    assert got.count("bad") == pin.MAX_FAILS_PER_IP
    assert got.count("locked") == 12 - pin.MAX_FAILS_PER_IP
    assert await pin.check(hub.db, "1.2.3.4", "482913") == "locked"


async def test_a_right_pin_leaves_no_failed_try(hub):
    await pin.set_pin(hub.db, "482913")
    assert await pin.check(hub.db, "1.2.3.4", "482913") == "ok"
    assert await one(hub, "SELECT COUNT(*) FROM os_attempts WHERE ok=0") == 0


async def test_files_sent_up_side_by_side_stay_within_the_limit(hub, tmp_path):
    await hub.make("bob")
    ctx = AuthContext("bob", "claude_code", "local", "permanent", None, frozenset(), "t")
    settings = SimpleNamespace(db_path=str(tmp_path / "hub.db"))
    async with hub.db.write() as c:
        for n in range(attachments.MAX_PENDING - 1):
            await c.execute(
                "INSERT INTO attachments(id, room_id, uploader_id, name, mime, size, sha256, is_image, created_at)"
                " VALUES (?,'room-general','bob','x','text/plain',1,'x',0,?)",
                (f"a{n}", now()),
            )
    ups = [UploadFile(io.BytesIO(b"hello"), filename="a.txt") for _ in range(2)]
    got = await at_once(
        hub.db,
        *(attachments.save_upload(hub.db, settings, ctx, {"id": "room-general"}, u) for u in ups),
    )
    assert sorted(type(r).__name__ for r in got) == ["HubError", "dict"]
    kept = [p for p in attachments.attachments_root(settings).rglob("*") if p.is_file()]
    assert len(kept) == 1  # and the refused one leaves no file behind


# ----- told twice, or by nobody
async def test_an_overload_reported_twice_at_once_is_told_once(hub):
    owner = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
    bad = {"load": [90, 90, 90], "alert": "Load 147 on 12 cores."}
    await at_once(hub.db, *(machines.report(hub.db, owner, "mini", bad, None) for _ in range(3)))
    assert await alerts(hub) == ["machine_overload"]


async def test_an_admission_made_twice_at_once_is_told_once_and_not_never(hub, monkeypatch):
    monkeypatch.setattr(gates, "ON", True)
    await hub.make("bob")
    said = list(admissions.PATTERNS)[:1]
    await at_once(
        hub.db, *(admissions.check(hub.db, None, "bob", said, task_id=None) for _ in range(2))
    )
    assert await alerts(hub) == ["gate_admission"]


async def test_new_tools_are_said_once_to_two_calls_at_once(hub):
    await hub.make("bob")
    who = AuthContext("bob", "claude_code", "local", "permanent", None, frozenset(), "t")

    class Mcp:
        async def offer(self, *_):
            return tool_lists.Offer(("a_new_tool", "read_inbox"), "y")

    state = SimpleNamespace(mcp=Mcp(), db=hub.db)
    old = json.dumps({"hash": "x", "names": ["read_inbox"]})
    await put(hub, "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)", tool_lists.LIST + "bob", old, now())  # fmt: skip
    got = await at_once(hub.db, *(tool_lists.news(state, who) for _ in range(3)))
    assert sum(bool(r) for r in got) == 1


async def test_a_token_reminder_is_posted_once_by_two_passes(hub):
    await hub.make("bob")
    later = datetime.now(UTC) + timedelta(days=200)
    got = await at_once(
        hub.db, *(rotation.check_rotation(hub.db, None, 90, lambda: later) for _ in range(2))
    )
    said = [a for a in await alerts(hub) if a == "token-rotation:bob"]
    assert len(said) == 1 and sum("bob" in r for r in got) == 1


async def test_a_change_of_plan_state_is_said_once_by_two_passes(hub, monkeypatch):
    async def accounts(_db):
        return ["acc"]

    async def usage(*_):
        return {"state": "THROTTLE" if "THROTTLE" in plan.RANK else max(plan.RANK, key=plan.RANK.__getitem__)}  # fmt: skip

    monkeypatch.setattr(plan, "accounts", accounts)
    monkeypatch.setattr(plan, "usage", usage)
    got = await at_once(hub.db, plan.watch(hub.db, None), plan.watch(hub.db, None))
    assert sorted(len(r) for r in got) == [0, 1], got


async def test_the_gap_after_a_sleep_is_said_once(hub):
    at = datetime.now(UTC)
    await put(hub, "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'x')", vitals.SWEPT_KEY, (at - timedelta(hours=3)).isoformat())  # fmt: skip
    state = SimpleNamespace()
    await at_once(hub.db, vitals.gap(hub.db, state, at), vitals.gap(hub.db, state, at))
    assert (await alerts(hub, "room-ops")).count("hub_away") == 1


async def test_a_silent_recorder_is_told_once_and_a_newer_loss_is_not_marked_as_told(hub):
    await hub.make("lead")
    await hub.make("eng")
    ts = now()
    await put(hub, "INSERT INTO teams(id, name, color, kind, host, room_id, lead_agent_id, policies, status, created_by, created_at, updated_at)"
              " VALUES ('tt','T','blue','claude_code','mini','room-general','lead','{}','running','ayman',?,?)", ts, ts)  # fmt: skip
    for a in ("lead", "eng"):
        await put(hub, "INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, added_at) VALUES ('tt',?,'x','engineer','m',?)", a, ts)  # fmt: skip
    held = {"lost": 3, "seen": 9, "lost_told": False, "at": ts}
    await put(hub, "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)", recorder.KEY + "eng", json.dumps(held), ts)  # fmt: skip
    got = await at_once(hub.db, recorder.sweep(hub.db, None), recorder.sweep(hub.db, None))
    assert sorted(got) == [[], ["eng"]]
    more = {**held, "lost": 5}  # what the pass judged said 3: it must not mark the 5 as told
    await put(hub, "UPDATE hub_state SET value=? WHERE key=?", json.dumps(more), recorder.KEY + "eng")  # fmt: skip
    news = recorder.News("eng", "lost", "x", {"lost_told": True}, held)
    later = datetime.now(UTC) + timedelta(
        days=1
    )  # past the hour in which the lead hears nothing new
    assert await recorder._tell(hub.db, None, [news], later) == []
    assert not json.loads(await one(hub, "SELECT value FROM hub_state WHERE key=?", recorder.KEY + "eng"))["lost_told"]  # fmt: skip


async def test_the_librarian_is_asked_for_one_pass_by_two_checks(hub):
    await hub.make("librarian", tier="owner") if False else None
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, scopes, created_at)"
            " VALUES (?, 'claude_code', 'permanent', 'local', '[]', ?)",
            (librarian.LIBRARIAN, now()),
        )
    later = datetime.now(UTC) + timedelta(hours=9)

    def check():
        return librarian.check_librarian(
            hub.db, None, pass_when_idle=True, clock=lambda: later, interval=timedelta(hours=4)
        )

    got = await at_once(hub.db, check(), check())
    assert sum(r is not None for r in got) == 1
    assert await one(hub, "SELECT COUNT(*) FROM messages WHERE room_id=?", librarian.DM_ROOM) == 1


async def test_held_requests_are_released_with_one_notice(hub):
    await hub.make("bob")
    mid, seq = await add_message(hub, "ayman")
    await put(hub, "INSERT INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at) VALUES ('bob',?,?,'ayman',?,?)",
              seq, mid, ago(minutes=1), ago(hours=1))  # fmt: skip
    got = await at_once(hub.db, quota.release(hub.db, None), quota.release(hub.db, None))
    assert sorted(got) == [0, 1]
    assert await one(hub, "SELECT COUNT(*) FROM messages WHERE json_extract(data,'$.kind')='quota_release'") == 1  # fmt: skip
    assert await one(hub, "SELECT notice_seq FROM quota_holds") is not None


async def test_a_card_whose_work_reached_main_says_so_once(hub):
    mid, _ = await add_message(hub, "ayman", kind="task", task=True)
    await put(hub, "UPDATE tasks SET state='review' WHERE message_id=?", mid)
    note = "merged abcdef123456"
    got = await at_once(hub.db, *(hygiene._mark_merged(hub.db, mid, note) for _ in range(2)))
    assert sorted(got) == [False, True]
    other = await at_once(hub.db, *(hygiene._mark_merged(hub.db, mid, f"merged {n}" * 2, any_note=True) for n in "ab"))  # fmt: skip
    assert other == [False, False]


async def test_an_alert_raised_by_two_sweeps_is_one_line(hub, monkeypatch):
    from hub.delivery import hook_presence

    await hub.make("bob")

    since = ago(minutes=10)

    async def waits(_db):
        return [("bob", since)]

    monkeypatch.setattr(attention, "ON", True)
    monkeypatch.setattr(hook_presence, "long_waits", waits)
    got = await at_once(hub.db, attention.collect(hub.db, None), attention.collect(hub.db, None))
    assert (await alerts(hub)).count("permission_wait") == 1, got


async def test_facts_are_read_from_a_message_once_by_two_sweeps(hub, monkeypatch):
    seen: list[str] = []

    async def read(_c, m, *_):
        seen.append(m["id"])
        return []

    monkeypatch.setattr(watch, "_read", read)
    cfg = watch.service.Config(mode="on")
    at = datetime.now(UTC)
    await watch.sweep(hub.db, at, cfg)  # the first run only notes where it starts
    mid, _ = await add_message(hub, "ayman", body="Tenure is live")
    await at_once(hub.db, watch.sweep(hub.db, at, cfg), watch.sweep(hub.db, at, cfg))
    assert seen == [mid]


# ----- one of two changes lost
async def test_what_two_hooks_displayed_at_once_is_both_remembered(hub):
    a, b = "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01ARZ3NDEKTSV4RRFFQ69G5FAW"
    await at_once(hub.db, *(inbox.record_displayed(hub.db, "bob", [i]) for i in (a, b)))
    kept = await one(hub, "SELECT value FROM hub_state WHERE key='displayed:bob'")
    assert sorted(json.loads(kept)) == [a, b]


async def test_a_scope_ayman_takes_away_is_not_given_back_by_the_sync(hub):
    await hub.make("spectre")

    async def narrow():
        await put(hub, "UPDATE agents SET scopes='[\"hub:read\"]' WHERE id='spectre'")

    await at_once(hub.db, narrow(), brain_defaults.sync(hub.db, None))
    assert await one(hub, "SELECT scopes FROM agents WHERE id='spectre'") == '["hub:read"]'


# ----- acted on what was no longer so
async def test_an_agent_that_connects_beside_the_sweep_stays_online(hub):
    await hub.make("bob")
    presence = Presence(hub.db, hub.app.state.notifier)
    await put(hub, "INSERT OR REPLACE INTO presence(agent_id, connected, status, heartbeat_at) VALUES ('bob',0,'idle',?)", ago(hours=9))  # fmt: skip

    async def connects():
        await put(hub, "UPDATE presence SET connected=1, heartbeat_at=? WHERE agent_id='bob'", now())  # fmt: skip

    got = await at_once(hub.db, connects(), presence.sweep_stale())
    assert "bob" not in got[1] and await one(hub, "SELECT status FROM presence WHERE agent_id='bob'") == "idle"  # fmt: skip


async def test_a_session_that_comes_back_beside_the_reaper_lives(hub):
    await hub.make("bob")
    await put(hub, "UPDATE agents SET lifecycle='session' WHERE id='bob'")
    await put(hub, "INSERT OR REPLACE INTO presence(agent_id, connected, status, heartbeat_at) VALUES ('bob',0,'offline',?)", ago(days=60))  # fmt: skip

    async def calls():
        await put(hub, "UPDATE presence SET heartbeat_at=? WHERE agent_id='bob'", now())

    got = await at_once(hub.db, calls(), reaper.reap_once(hub.db, hub.app.state.notifier))
    assert "bob" not in got[1] and await one(hub, "SELECT revoked_at FROM agents WHERE id='bob'") is None  # fmt: skip


async def test_a_file_that_is_sent_beside_the_cleaning_keeps_its_content(hub, tmp_path):
    settings = SimpleNamespace(db_path=str(tmp_path / "hub.db"))
    f = attachments.attachments_root(settings) / "room-general" / "a1"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"the only copy")
    await put(hub, "INSERT INTO attachments(id, room_id, uploader_id, name, mime, size, sha256, is_image, created_at)"
              " VALUES ('a1','room-general','ayman','x','text/plain',1,'x',0,?)", ago(days=30))  # fmt: skip
    mid, _ = await add_message(hub, "ayman")

    async def sends():
        await put(hub, "UPDATE attachments SET message_id=? WHERE id='a1'", mid)

    await at_once(hub.db, sends(), attachments.sweep_pending(hub.db, settings))
    assert f.read_bytes() == b"the only copy"


async def test_a_room_that_becomes_a_teams_beside_its_deletion_is_kept(hub):
    ts = now()
    await put(hub, "INSERT INTO rooms(id, name, kind, created_by, created_at) VALUES ('r1','old','group','ayman',?)", ts)  # fmt: skip

    async def taken():
        await put(hub, "INSERT INTO teams(id, name, color, kind, host, room_id, policies, status, created_by, created_at, updated_at)"
                  " VALUES ('tt','T','blue','claude_code','mini','r1','{}','running','ayman',?,?)", ts, ts)  # fmt: skip

    got = await at_once(hub.db, taken(), retention.delete_rooms(hub.db, "ayman", ["r1"], None))
    assert got[0] is None and got[1]["deleted"] == [] and await one(hub, "SELECT COUNT(*) FROM rooms WHERE id='r1'") == 1  # fmt: skip


async def test_a_message_that_was_sent_after_all_is_not_said_to_be_dead(hub):
    await hub.make("bob")
    await put(hub, "INSERT INTO role_messages(id, role, sender_id, sender, request, state, created_at) VALUES ('m1','ops','bob','{}','{}','sent',?)", now())  # fmt: skip
    await roles._dead(hub.db, None, {"id": "m1", "role": "ops", "sender_id": "bob"}, "gone", tell=True)  # fmt: skip
    assert await one(hub, "SELECT COUNT(*) FROM messages WHERE body LIKE '%was NOT sent%'") == 0


async def test_a_doorbell_handed_out_beside_the_re_arm_is_not_asked_for_again(hub, monkeypatch):
    """Two re-arms and a collection: the ring that was just handed to the host is not asked for a second time."""
    await hub.make("bob")
    at = datetime.now(UTC)
    _, seq = await add_message(hub, "ayman")
    await put(hub, "INSERT INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired, due_at) VALUES (?,'bob','ayman',?,3,'1,2,3',NULL)", seq, ago(hours=1))  # fmt: skip
    await put(hub, "INSERT INTO ladder_doorbells(agent_id, requested_at, sent_at, last_result) VALUES ('bob',?,?,'rung')", ago(hours=2), ago(hours=2))  # fmt: skip

    async def yes(*_a, **_k):
        return True

    async def no(*_a, **_k):
        return False

    monkeypatch.setattr(ladder, "_unread", yes)
    monkeypatch.setattr(ladder, "may_ring", yes)
    monkeypatch.setattr(ladder.rules, "hold_wake", no)

    async def handed_out():
        await put(hub, "UPDATE ladder_doorbells SET sent_at=? WHERE agent_id='bob'", now())

    await at_once(hub.db, handed_out(), ladder._rearm(hub.db, at))
    assert await one(hub, "SELECT sent_at FROM ladder_doorbells WHERE agent_id='bob'") is not None


async def test_two_programs_with_a_connection_each_are_kept_apart_too(hub):
    """The hub and its command line are two programs: no lock of one process helps there, the transaction does."""
    path = (await hub.db.fetchone("PRAGMA database_list"))["file"]
    other = await Database.open(path)
    try:
        got = await at_once(
            hub.db, *(vitals.gap(d, None, datetime.now(UTC) + timedelta(hours=3)) for d in (hub.db, other))
        )  # fmt: skip
        assert got == [None, None]
        await pin.set_pin(hub.db, "482913")
        tries = [pin.check(d, "9.9.9.9", "000000") for d in (hub.db, other) for _ in range(6)]
        assert (await at_once(hub.db, *tries)).count("bad") == pin.MAX_FAILS_PER_IP
    finally:
        await other.close()


async def test_two_changes_of_one_mode_at_once_both_stay_and_a_name_is_given_once(hub):
    got = await at_once(hub.db, *(rules.create_ruleset(hub.db, "ayman", {"name": "Focus"}) for _ in range(2)))  # fmt: skip
    assert sorted(getattr(r, "status_code", 200) for r in got) == [200, 409], got
    rid = next(r for r in got if isinstance(r, dict))["id"]
    changes: list[dict[str, Any]] = [{"name": "Deep work"}, {"description": "no pings"}]
    await at_once(hub.db, *(rules.update_ruleset(hub.db, "ayman", rid, b) for b in changes))
    row = await hub.db.fetchone("SELECT name, description FROM rulesets WHERE id=?", (rid,))
    assert tuple(row) == ("Deep work", "no pings")

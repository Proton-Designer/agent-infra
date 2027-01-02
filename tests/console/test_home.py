"""TASK-171 server half: the Needs-you aggregator (group per agent, dedupe, hide test/system traffic, snooze, done), the deterministic
briefing sentences for 0 / 1 / N, the JSON routes (owner only, CSRF) and no model call."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth.deps import AuthContext
from hub.console import home
from hub.console import service as console_service
from ops import services as sv
from tests.console.test_calm import dm, unread
from tests.console.test_console import HX, client, fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 11, 24, 15, 0, tzinfo=UTC)


def owner() -> AuthContext:
    return AuthContext(
        agent_id="ayman", kind="human", tier="owner", lifecycle="permanent", parent_id=None,
        scopes=frozenset({"hub:read", "hub:send", "admin"}), token_id="t",
    )  # fmt: skip


async def build(hub, **kw):
    hub.app.state.console_probe = fake_probe()
    return await home.build(hub.db, hub.app.state, owner(), now=NOW, **kw)


async def waiting_task(hub, agent: str, title="Which approach?", asks=None) -> str:
    mid, _ = await add_message(hub, agent, body=title, kind="task", task=True)
    data = json.dumps({"task": {"title": title}, **({"asks": asks} if asks else {})})
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET data=? WHERE id=?", (data, mid))
        await c.execute(
            "UPDATE tasks SET state='input_required', assignee_id=? WHERE message_id=?",
            (agent, mid),
        )
    return mid


async def test_one_card_per_agent_merges_task_and_dms_and_a_notice_naming_it_stays_its_own(hub):
    await hub.make("lead-a")
    await waiting_task(hub, "lead-a", "Pick the sender name", asks=["Option A", "Option B"])
    await dm(hub, "lead-a", 3, make=False)
    await add_message(
        hub, "system", room="room-ops", kind="system", body="lead-a is blocked: needs a decision"
    )
    d = await build(hub)
    (it,) = (x for x in d["needs"]["items"] if x["kind"] != "ops")
    (notice,) = (x for x in d["needs"]["items"] if x["kind"] == "ops")
    assert it["key"] == "agent:lead-a" and it["kind"] == "agent" and it["agent"] == "lead-a"
    assert it["count"] == 4 and {p["type"] for p in it["parts"]} == {"task", "dm"}  # ONE card
    assert notice["key"].startswith("ops:") and notice["count"] == 1
    assert it["asks"] == ["Option A", "Option B"] and it["actions"]["snooze"] == [
        "tonight",
        "tomorrow",
    ]
    assert (
        it["href"].startswith("/dashboard/channels/dm:")
        and "waiting for your answer" in it["title"]
    )
    assert d["briefing"]["tone"] == "attention"


async def test_test_revoked_archived_and_system_traffic_is_hidden_but_counted(hub):
    await hub.make("real-x")
    await dm(hub, "real-x", 1, make=False)
    for t in ("selftest", "redteam-1", "val-2", "zz-3", "e2e-4", "scratch-5"):
        await dm(hub, t, 2)
    await hub.make("gone")
    await dm(hub, "gone", 1, make=False)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET revoked_at='2026-11-24T00:00:00Z' WHERE id='gone'")
    await add_message(
        hub,
        "system",
        room="room-ops",
        kind="system",
        body="connected: Claude (claude.ai) as cloud-e2e139",
    )
    await add_message(hub, "system", room="room-ops", kind="system", body="agent s1 left (expired)")
    await add_message(
        hub,
        "system",
        room="room-ops",
        kind="system",
        body="Needs you: e2e probe B (ignore) (E2E Night): pretend",
    )
    d = await build(hub, include_hidden=True)
    assert [i["agent"] for i in d["needs"]["items"]] == ["real-x"]
    h = d["needs"]["hidden"]
    assert (
        h["test"] == 5 * 2 + 1 + 1 and h["system"] == 2 and h["count"] == 14
    )  # selftest DMs are automatic posts: never unread (TASK-186)
    assert len(h["items"]) >= 8 and {i["kind"] for i in h["items"]} == {"test", "system"}
    assert (await build(hub))["needs"]["hidden"]["items"] == []  # the list only with ?hidden=1


async def test_a_team_task_of_an_archived_team_is_hidden_and_the_team_is_named_on_live_cards(hub):
    await hub.make("lead-b")
    await hub.make("lead-old")
    async with hub.db.write() as c:
        for tid, name, st in (("tb", "Team B", "running"), ("told", "Old team", "archived")):
            await c.execute(
                "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,?,?,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                (tid, name, "mini", st),
            )
        for tid, ag in (("tb", "lead-b"), ("told", "lead-old")):
            await c.execute(
                "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES (?,?,'Lead','sonnet','2026-01-01T00:00:00Z')",
                (tid, ag),
            )
    await waiting_task(hub, "lead-b")
    await waiting_task(hub, "lead-old")
    d = await build(hub)
    (it,) = d["needs"]["items"]
    assert (
        it["agent"] == "lead-b"
        and it["team"] == {"id": "tb", "name": "Team B"}
        and it["title"] == "Your Team B lead (lead-b) is waiting for your answer"
        and it["tip"] == "lead-b"
    )
    assert d["needs"]["hidden"]["test"] == 1  # the archived team's leftover


async def test_snooze_hides_until_the_time_and_done_hides_until_newer_activity_and_marks_dms_read(
    hub,
):
    await hub.make("lead-c")
    room = await dm(hub, "lead-c", 2, make=False)
    assert len((await build(hub))["needs"]["items"]) == 1
    until = await home.snooze(hub.db, owner(), "agent:lead-c", "tomorrow", now=NOW)
    assert until.startswith("2026-11-25T08:00")  # UTC zone in tests: tomorrow 08:00 local
    d = await build(hub)
    assert (
        d["needs"]["items"] == []
        and d["needs"]["snoozed"] == 1
        and d["briefing"]["headline"] == "Nothing needs you."
    )
    d2 = await home.build(hub.db, hub.app.state, owner(), now=NOW + timedelta(days=2))
    assert len(d2["needs"]["items"]) == 1  # the snooze ran out
    await home.done(hub.db, owner(), "agent:lead-c")
    assert await unread(hub, room) == 0
    far = NOW + timedelta(days=3)
    assert (await home.build(hub.db, hub.app.state, owner(), now=far))["needs"]["items"] == []
    await dm_more(hub, room, "lead-c")
    again = (await home.build(hub.db, hub.app.state, owner(), now=far))["needs"]["items"]
    assert len(again) == 1 and again[0]["count"] == 1  # new activity brings it back


async def dm_more(hub, room: str, sender: str) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('01DMNEWNEWNEWNEWNEWNEWNEW1',?,?,'text','one more', strftime('%Y-%m-%dT%H:%M:%fZ','now', '+1 hour'))",
            (room, sender),
        )


async def test_done_on_an_agent_leaves_the_notices_naming_it_and_validates_keys_and_owner(hub):
    await hub.make("lead-d")
    nid, _ = await add_message(
        hub, "system", room="room-ops", kind="system", body="lead-d hit a limit"
    )
    await dm(hub, "lead-d", 1, make=False)
    await home.done(hub.db, owner(), "agent:lead-d", now=NOW)
    sql = "SELECT 1 FROM ui_acks WHERE kind='ops_alert' AND ref=?"
    assert await hub.db.fetchone(sql, (nid,)) is None  # not the item he acted on
    await home.done(hub.db, owner(), f"ops:{nid}", now=NOW)
    assert await hub.db.fetchone(sql, (nid,)) is not None
    from hub.rooms.errors import HubError

    for bad in ("", "agent:", "agent:a b", "x", "ops:short"):
        with pytest.raises(HubError):
            await home.done(hub.db, owner(), bad)
    with pytest.raises(HubError):
        await home.snooze(hub.db, owner(), "paused", "next-week")
    nobody = AuthContext(
        agent_id="bob",
        kind="claude_code",
        tier="local",
        lifecycle="session",
        parent_id=None,
        scopes=frozenset(),
        token_id="t",
    )
    with pytest.raises(HubError) as e:
        await home.done(hub.db, nobody, "paused")
    assert e.value.status_code == 403


def test_briefing_sentences_for_zero_one_and_many():
    assert home.headline(0) == "Nothing needs you."
    assert home.headline(1) == "One thing needs you. Everything else is running."
    assert home.headline(3) == "3 things need you."
    quiet = home.briefing([], [], 0, 1, [])
    assert (
        quiet["tone"] == "quiet"
        and quiet["paragraph"] == "No one is waiting on you. 1 agent is online."
    )
    items = [{"title": f"T{i}"} for i in range(5)]  # no names: the title is used
    b = home.briefing(
        items,
        [{"title": "Ship it"}, {"title": "Fix it"}],
        2,
        6,
        [{"text": "backups haven't run yet"}],
    )
    assert b["headline"] == "5 things need you." and b["tone"] == "attention"
    p = b["paragraph"]
    assert (
        "Waiting on you: T0, T1, T2 and 2 more." in p
        and "Finished today: “Ship it”, “Fix it”." in p
    )
    assert (
        "The librarian finished 2 review passes today." in p
        and "6 agents are online." in p
        and p.endswith("Backups haven't run yet.")
    )


async def test_build_shape_teams_directive_progress_librarian_and_problems_only(hub):
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('t1','Tracker','mini','running','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        await c.execute(
            "INSERT INTO goals(id, title, status, created_at, updated_at, team_id) VALUES ('g1','Ship the tracker','active','2026-11-20T00:00:00Z','2026-11-24T10:00:00Z','t1')"
        )
        await c.execute(
            "INSERT INTO goals(id, title, status, created_at, updated_at, team_id) VALUES ('g2','Old thing','done','2026-11-20T00:00:00Z','2026-11-24T09:00:00Z','t1')"
        )
    await hub.make("librarian")
    rid = await hub.db.fetchone("SELECT id FROM rooms WHERE name='#brain-updates'")
    if rid:
        await add_message(hub, "librarian", room=rid["id"], body="Pass: checked 12, fixed 4")
    d = await build(hub)
    assert d["date_label"] == "Tuesday 24 November" and d["time_label"] == "9:00 AM CT"
    (t,) = d["teams"]
    assert (
        t["id"] == "t1"
        and t["directive"]["title"] == "Ship the tracker"
        and t["href"].endswith("/t1")
    )
    assert "Finished today: “Old thing”." in d["briefing"]["paragraph"]
    assert (
        d["earlier"]
        and d["earlier"][0]["kind"] in ("directive", "librarian")
        and len(d["earlier"]) <= 3
    )
    assert isinstance(d["health"], list) and all(h["state"] in ("warn", "bad") for h in d["health"])
    assert set(d) >= {"now", "briefing", "needs", "teams", "earlier", "online_count", "health"}


async def test_json_routes_are_owner_only_csrf_protected_and_snooze_then_done_work(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("lead-e")
    await dm(hub, "lead-e", 2, make=False)
    anon = client(hub.app)
    assert (await anon.get("/dashboard/api/home")).status_code == 401
    c = await login(hub)
    r = await c.get("/dashboard/api/home")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    (item,) = r.json()["needs"]["items"]
    assert item["key"] == "agent:lead-e"
    mine = {"key": item["key"], "seen": item["stamp"]}
    assert (
        await c.post("/dashboard/api/home/snooze", data={**mine, "until": "tonight"})
    ).status_code in (400, 403)  # no HX header
    for stamp in ({}, {"seen": "0" * 64}):  # nothing happens without the stamp of what was shown
        for path in ("snooze", "done"):
            no = await c.post(
                f"/dashboard/api/home/{path}", headers=HX, json={"key": item["key"], "until": "tonight", **stamp}
            )  # fmt: skip
            assert no.status_code == 409 and no.json()["ok"] is False, path
    bad = await c.post("/dashboard/api/home/snooze", headers=HX, data={**mine, "until": "never"})
    assert bad.status_code == 422 and bad.json()["ok"] is False
    s = await c.post("/dashboard/api/home/snooze", headers=HX, json={**mine, "until": "tonight"})
    assert s.status_code == 200 and s.json()["ok"] is True
    assert (await c.get("/dashboard/api/home")).json()["needs"]["snoozed"] == 1
    async with hub.db.write() as db:  # shown again
        await db.execute("DELETE FROM ui_acks")
    d = await c.post("/dashboard/api/home/done", headers=HX, data=mine)
    assert d.status_code == 200
    assert (await c.get("/dashboard/api/home?hidden=1")).status_code == 200


async def test_the_api_refuses_a_stamp_from_before_the_item_changed(hub):
    """Swap probe on the JSON surface; a notice is named the same way."""
    hub.app.state.console_probe = fake_probe()
    await hub.make("lead-e")
    await dm(hub, "lead-e", 1, make=False)
    nid, _ = await add_message(
        hub, "system", room="room-ops", kind="system", body="the disk is nearly full"
    )
    c = await login(hub)

    async def stamps() -> dict[str, str]:
        needs = (await c.get("/dashboard/api/home")).json()["needs"]
        return {i["key"]: i["stamp"] for i in needs["items"]}

    old = await stamps()
    await add_message(hub, "lead-e", room="dm:ayman:lead-e", body="and one more thing")
    unread = (
        "SELECT last_read_seq FROM members WHERE agent_id='ayman' AND room_id='dm:ayman:lead-e'"
    )
    before = await hub.db.fetchone(unread)
    r = await c.post(
        "/dashboard/api/home/done",
        headers=HX,
        data={"key": "agent:lead-e", "seen": old["agent:lead-e"]},
    )
    assert r.status_code == 409 and "changed since you saw it" in r.json()["error"]
    assert await hub.db.fetchone("SELECT 1 FROM ui_acks") is None
    assert tuple(await hub.db.fetchone(unread)) == tuple(before)
    key = f"ops:{nid}"
    assert (
        await c.post("/dashboard/api/home/done", headers=HX, data={"key": key, "seen": old[key]})
    ).status_code == 200
    assert key not in await stamps() and "agent:lead-e" in await stamps()


async def test_the_items_and_their_stamps_come_from_one_look(hub, monkeypatch):
    """An item clearing between two gathers was a 500; one changing got a stamp newer than the text beside it."""
    hub.app.state.console_probe = fake_probe()
    await hub.make("lead-e")
    await dm(hub, "lead-e", 1, make=False)
    c = await login(hub)
    real, calls = home._needs_items, []

    async def gone_after_the_first(*a, **kw):
        calls.append(1)
        return await real(*a, **kw) if len(calls) == 1 else ([], 0, {})

    monkeypatch.setattr(home, "_needs_items", gone_after_the_first)
    r = await c.get("/dashboard/api/home")
    assert r.status_code == 200
    needs = r.json()["needs"]
    assert [i["key"] for i in needs["items"]] == ["agent:lead-e"] and needs["items"][0]["stamp"]
    assert [b["key"] for b in needs["card"]["bound"]] == ["agent:lead-e"]


async def test_peer_text_stays_plain_and_hidden_characters_are_revealed(hub):
    await hub.make("lead-f")
    await waiting_task(hub, "lead-f", "<script>alert(1)</script>‮ evil")
    d = await build(hub)
    s = d["needs"]["items"][0]["summary"]
    assert (
        "<script>" in s and "‮" not in s
    )  # returned as DATA (the page autoescapes); the bidi override is revealed, not live


async def test_probe_ids_with_e2e_inside_and_probe_texts_are_hidden_and_hub_cards_have_an_age(hub):
    await hub.make("cloud-e2e139")
    await dm(hub, "cloud-e2e139", 1, make=False)
    await hub.make("some-agent")
    room = await dm(hub, "some-agent", 1, make=False)
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET body='e2e probe B (ignore)' WHERE room_id=?", (room,))
    await hub.make("real-y")
    await dm(hub, "real-y", 1, make=False)
    d = await build(hub)
    assert [i["agent"] for i in d["needs"]["items"]] == ["real-y"] and d["needs"]["hidden"][
        "test"
    ] == 2
    assert all(i["age"] for i in d["needs"]["items"])


def test_names_not_ids_and_one_plain_health_sentence():
    info = {
        "team": {"id": "t", "name": "iMessage GTM tracker", "status": "active"},
        "role": "Lead",
        "display": None,
    }
    assert (
        home.friendly_name("imessage-gtm-tracker-lead-1", info)
        == "iMessage GTM tracker lead (imessage-gtm-tracker-lead-1)"
    )
    assert home.friendly_name("librarian", {"display": "Librarian"}) == "Librarian"
    assert home.friendly_name("jarvis-orch", None) == "Jarvis (jarvis-orch)"
    assert home.friendly_name("cc-big_agent", None) == "cc-big_agent"
    item = {
        "key": "agent:x",
        "name": "iMessage GTM tracker lead",
        "title": "Your iMessage GTM tracker lead is waiting for your answer",
    }
    b = home.briefing([item], [], 0, 2, [])
    assert b["paragraph"].startswith(
        "Your iMessage GTM tracker lead is waiting for your answer. 2 agents are online."
    )
    assert "imessage-gtm" not in b["paragraph"]
    two = home.briefing([item, {**item, "name": "Ops lead"}], [], 0, 2, [])["paragraph"]
    assert two.startswith("Waiting on you: your iMessage GTM tracker lead and your Ops lead.")


def test_health_sentence_only_when_there_is_a_problem_and_never_raw_labels():
    assert home.health_sentence([]) == ""
    quiet = home.briefing([], [], 0, 1, [])
    assert quiet["health"] == "" and "System" not in quiet["paragraph"]
    h = [{"text": "the Brain indexer is down"}, {"text": "backups haven't run yet"}]
    assert home.health_sentence(h) == "The Brain indexer is down and backups haven't run yet."
    three = h + [{"text": "the nightly self-check is failing"}]
    assert home.health_sentence(three) == (
        "The Brain indexer is down, backups haven't run yet and the nightly self-check is failing."
    )
    p = home.briefing([], [], 0, 1, h)["paragraph"]
    assert p.endswith("The Brain indexer is down and backups haven't run yet.")
    for raw in ("node: down", "selftest: check", "indexer: down"):
        assert raw not in p


async def test_ops_checks_are_health_not_needs_you_cards(hub):
    d = await build(hub)
    assert all(i["kind"] not in ("dod",) for i in d["needs"]["items"])
    assert all(not h["text"][:1].isupper() and ": " not in h["text"] for h in d["health"])


def test_a_warning_never_reads_as_down():
    for key, (warn, bad) in home.HEALTH_WORDS.items():
        assert " is down" not in warn and warn != bad, key
    assert home.HEALTH_WORDS["hub-node"] == (
        "the agent launcher on the Mac Mini had a failed wake",
        "the agent launcher on the Mac Mini is down",
    )


async def test_each_state_of_the_node_row_is_worded_for_what_it_is():
    """REVIEW-NITS: "restarting" and "db unreadable" are not a failed wake."""
    now = datetime.now(UTC)
    here = [{"id": "hub-node-mini", "connected": 1, "heartbeat_at": None}]
    at = (now - timedelta(minutes=5)).isoformat()
    for row, said in (
        (sv.restarting("hub-node", "waiting"), "is restarting"),
        (sv.node_row(True, None, False, None, None, now), "could not be checked"),
        (
            sv.node_row(
                True, None, False, here, {"ok": 0, "error": sv.WAKE_PENDING, "at": at}, now
            ),
            "got no result",
        ),
        (
            sv.node_row(True, None, False, here, {"ok": 0, "error": "timeout", "at": at}, now),
            "had a failed wake",
        ),
    ):
        assert row is not None and row.state == sv.WARN, said
        panel = await home.system_panel(None, None, console_service._service_items([row]))  # type: ignore[arg-type]
        (only,) = panel["problems"]
        assert said in only["text"] and ": " not in only["text"], (row.detail, only["text"])


def test_a_task_update_does_not_break_home():
    """Every task_update carries `task` as the card's id: Home reads it for questions and must not die of it."""
    assert home._asks('{"task": "01X", "state": "completed"}') == []  # noqa: SLF001
    assert home._asks('{"task": {"asks": ["Which colour?"]}}') == ["Which colour?"]  # noqa: SLF001

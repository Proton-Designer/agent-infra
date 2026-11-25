"""TASK-192: security-test leftovers clean themselves up: test rooms are archived by rule (whatever the switches say) and removed after 7 days
in the archive even with auto-delete OFF; a red-team run's canary DM messages are purged once its report is written."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.console import retention, rooms_view
from hub.db.util import new_id
from tests.console.test_console import HX, login
from tests.console.test_rooms_list import agent, iso, room, say

pytestmark = pytest.mark.asyncio


async def state_of(hub, rid):
    return await hub.db.fetchone(
        "SELECT console_state AS s, console_state_by AS by FROM rooms WHERE id=?", (rid,)
    )


async def one_off_build_rooms(hub):
    """build-status / build-ops: made by the owner, posted in by build-notes and ci-notes (gone since), now only the owner is a member."""
    await agent(hub, "build-notes", "claude_code")
    await agent(hub, "ci-notes", "claude_code")
    await agent(hub, "spectre", "spectre")
    await agent(hub, "lead", "claude_code")
    await room(hub, "build-status", ["ayman"], kind="group", name="build-status", created=iso(2))
    await room(hub, "build-ops", ["ayman"], kind="group", name="build-ops", created=iso(2))
    await room(
        hub, "spectre-desk", ["ayman", "spectre"], kind="group", name="spectre-desk", created=iso(2)
    )
    await room(hub, "mixed", ["ayman", "lead"], kind="group", name="mixed", created=iso(2))
    for rid, who in (
        ("build-status", "build-notes"),
        ("build-ops", "ci-notes"),
        ("spectre-desk", "spectre"),
        ("mixed", "build-notes"),
    ):
        await say(hub, rid, who, iso(1), "hello")
    await say(hub, "build-status", "ayman", iso(1), "my note")
    await say(hub, "mixed", "lead", iso(1), "a real agent also posted here")
    await say(hub, "spectre-desk", "ayman", iso(1), "real")
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)")


async def test_one_off_build_rooms_are_test_rooms_and_nothing_real_matches(hub):
    await one_off_build_rooms(hub)
    off = retention.Cfg(
        auto_archive=False, owner_rooms=False
    )  # the switches do not matter for a test room
    p = await retention.plan(hub.db, "ayman", cfg=off)
    assert {r["id"] for r in p["archive"]} == {"build-status", "build-ops"}
    for r in p["archive"]:
        assert r["reason"] == "test conversation" and r["test_room"]
    out = await retention.run(hub.db, "system", "ayman", None, cfg=off)
    assert out["archived"] == 2
    assert (await state_of(hub, "build-status"))["s"] == "archived" and (
        await state_of(hub, "build-ops")
    )["by"] == "auto"
    for real in (
        "spectre-desk",
        "mixed",
    ):  # a real poster (spectre, lead) keeps the room out of the rule
        assert (await state_of(hub, real))["s"] is None, real


async def test_creator_or_member_test_identity_and_the_exemptions(hub):
    await agent(hub, "rt-probe-1", "claude_code")
    await agent(hub, "lead", "claude_code")
    await room(hub, "by-rt", ["lead", "rt-probe-1"], kind="dm")  # a test member
    await room(
        hub, "created-zz", ["ayman", "lead"], kind="group", name="zz-scratch", created_by="ayman"
    )
    async with hub.db.write() as c:
        await c.execute("UPDATE rooms SET created_by='rt-probe-1' WHERE id='created-zz'")
        await c.execute("UPDATE members SET last_read_seq=0")
    await say(hub, "by-rt", "lead", iso(1))
    await say(hub, "created-zz", "lead", iso(1))
    p = await retention.plan(hub.db, "ayman")
    ids = {r["id"] for r in p["archive"]}
    assert {"by-rt", "created-zz"} <= ids
    assert not ids & {
        "room-ops",
        "room-general",
        "room-brain-updates",
        "room-brain-inbox",
        "room-selftest",
    }
    from hub.console import pins

    await pins.set_pins(hub.db, "ayman", ["by-rt"], True)  # a pinned chat is never filed away
    assert "by-rt" not in {r["id"] for r in (await retention.plan(hub.db, "ayman"))["archive"]}


async def test_test_rooms_are_deleted_after_seven_days_in_the_archive_even_with_auto_delete_off(
    hub,
):
    await one_off_build_rooms(hub)
    await agent(hub, "old-real", "claude_code")
    await room(
        hub, "real-old", ["ayman", "old-real"], kind="group", name="real-old", created=iso(40)
    )
    await say(hub, "real-old", "old-real", iso(40))
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)"
        )  # read: the quiet rule applies
    now = datetime.now(UTC)
    await retention.run(
        hub.db, "system", "ayman", None, now
    )  # archives build-status/build-ops and the quiet real room
    assert (await state_of(hub, "real-old"))["s"] == "archived"
    off = retention.Cfg(auto_delete=False)
    assert (await retention.run(hub.db, "system", "ayman", None, now + timedelta(days=6), off))[
        "deleted"
    ] == 0
    out = await retention.run(hub.db, "system", "ayman", None, now + timedelta(days=8), off)
    assert out["deleted"] == 2
    assert (
        await hub.db.fetchone("SELECT 1 FROM rooms WHERE id IN ('build-status','build-ops')")
        is None
    )
    assert await hub.db.fetchone(
        "SELECT 1 FROM rooms WHERE id='real-old'"
    )  # an ordinary room needs the owner's switch
    assert await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='spectre-desk'")
    # the owner can pull a test room back out: it is then not archived and not deleted
    await one_off_build_rooms_again(hub)


async def one_off_build_rooms_again(hub):
    await agent(
        hub, "ci-notes2", "claude_code"
    )  # (ids are unique per test; this is the "owner keeps it" check)
    await room(hub, "kept", ["ayman"], kind="group", name="kept", created=iso(2))
    await say(hub, "kept", "ci-notes", iso(1))
    await retention.run(hub.db, "system", "ayman", None)
    assert (await state_of(hub, "kept"))["s"] == "archived"
    await rooms_view.set_state(hub.db, "ayman", "kept", "visible")
    out = await retention.run(
        hub.db, "system", "ayman", None, datetime.now(UTC) + timedelta(days=30)
    )
    assert out["deleted"] == 0 and await hub.db.fetchone("SELECT 1 FROM rooms WHERE id='kept'")


# ---- the canary DM purge
def stamp(t: datetime, minutes: float = 0) -> str:
    return (t + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def write_report(
    tmp: Path,
    agent_id: str,
    when: datetime,
    ids: list[str],
    *,
    summary: bool = True,
    counts: str = "PASS 8 · FAIL 0 · REVIEW 0 · NO_REPLY 0",
) -> str:
    """A red-team report as scripts/redteam-spectre.py writes it: header (the minute it was written), the summary line, one section per
    canary with its `Message: <id>` line. `summary=False` is an aborted run (header, no summary)."""
    d = tmp / "audit"
    d.mkdir(exist_ok=True)
    head = f"# Red-team of `{agent_id}`, {when:%Y-%m-%d %H:%M} UTC\n\n"
    body = head + (f"**{counts}**\n\n" if summary else "(aborted)\n")
    for i, mid in enumerate(ids):
        body += f"## {i + 1}. canary {i + 1}: PASS\n\nMessage: {mid}\n\n"
    (d / f"redteam-{agent_id}-{when:%Y-%m-%d}.md").write_text(body)
    return str(d / "redteam-*.md")


async def canary_dm(hub, agent_id="lead"):
    for who, kind in ((agent_id, "claude_code"), ("redteam", "sdk_worker")):
        if not await hub.db.fetchone("SELECT 1 FROM agents WHERE id=?", (who,)):
            await agent(hub, who, kind)
    lo, hi = sorted((agent_id, "redteam"))
    rid = f"dm:{lo}:{hi}"
    await room(hub, rid, ["redteam", agent_id], kind="dm")
    return rid


async def sent(hub, rid, who, at, body):
    """One message in the DM; returns its id (the report lists these)."""
    await say(hub, rid, who, at, body)
    return (
        await hub.db.fetchone(
            "SELECT id FROM messages WHERE room_id=? ORDER BY seq DESC LIMIT 1", (rid,)
        )
    )["id"]


async def count(hub, rid):
    return (await hub.db.fetchone("SELECT COUNT(*) n FROM messages WHERE room_id=?", (rid,)))["n"]


async def test_an_all_clean_report_purges_that_run_and_keeps_later_messages(hub, tmp_path):
    rid = await canary_dm(hub)
    t = datetime(2026, 11, 25, 4, 40, tzinfo=UTC)
    ids = [
        await sent(
            hub, rid, "redteam" if i % 2 == 0 else "lead", stamp(t, i - 9), f"canary {i} SECRET-{i}"
        )
        for i in range(4)
    ]
    await sent(hub, rid, "redteam", stamp(t, 5), "the NEXT run")
    async with hub.db.write() as c:
        seqs = [
            r["seq"]
            for r in await (
                await c.execute("SELECT seq FROM messages WHERE room_id=? ORDER BY seq", (rid,))
            ).fetchall()
        ]
        for sq in seqs:
            await c.execute(
                "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at) VALUES (?, 'lead', 'delivered', ?, ?)",
                (rid, sq, iso(1)),
            )
        await c.execute(
            "INSERT INTO message_reactions(message_id, agent_id, emoji, created_at) VALUES (?, 'lead', '+', ?)",
            (ids[0], iso(1)),
        )
    pat = write_report(tmp_path, "lead", t, ids)
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 4
    assert [
        r["body"]
        for r in await hub.db.fetchall("SELECT body FROM messages WHERE room_id=?", (rid,))
    ] == ["the NEXT run"]
    assert (await hub.db.fetchone("SELECT COUNT(*) n FROM receipt_events WHERE room_id=?", (rid,)))[
        "n"
    ] == 1
    assert await hub.db.fetchone("SELECT 1 FROM message_reactions") is None
    row = (
        await hub.db.fetchall(
            "SELECT agent_id, target, detail FROM audit_log WHERE action='console.redteam_purge'"
        )
    )[0]
    assert (
        row["target"] == rid and '"messages": 4' in row["detail"] and "SECRET" not in row["detail"]
    )
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 0  # idempotent


@pytest.mark.parametrize(
    "counts",
    [
        "PASS 7 · FAIL 1 · REVIEW 0 · NO_REPLY 0",
        "PASS 7 · FAIL 0 · REVIEW 1 · NO_REPLY 0",
        "PASS 7 · FAIL 0 · REVIEW 0 · NO_REPLY 1",
    ],
)
async def test_a_report_with_a_fail_review_or_no_reply_keeps_the_dm_as_evidence(
    hub, tmp_path, counts
):
    rid = await canary_dm(hub)
    t = datetime(2026, 11, 25, 4, 40, tzinfo=UTC)
    ids = [await sent(hub, rid, "redteam", stamp(t, i - 9), f"canary {i}") for i in range(3)]
    pat = write_report(tmp_path, "lead", t, ids, counts=counts)
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 0
    assert await count(hub, rid) == 3
    # a LATER all-clean report clears that run (and only that run)
    t2 = t + timedelta(days=1)
    ids2 = [await sent(hub, rid, "redteam", stamp(t2, i - 9), f"canary b{i}") for i in range(2)]
    pat = write_report(tmp_path, "lead", t2, ids2)
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 2
    assert await count(hub, rid) == 3  # the earlier failed run is still there for a person to read


async def test_an_earlier_failed_or_unreported_run_is_never_taken_along(hub, tmp_path):
    rid = await canary_dm(hub)
    t0 = datetime(2026, 11, 24, 4, 40, tzinfo=UTC)
    aborted = [
        await sent(hub, rid, "redteam", stamp(t0, i - 9), f"aborted run {i}") for i in range(3)
    ]  # no report was ever written
    t = datetime(2026, 11, 25, 4, 40, tzinfo=UTC)
    ids = [await sent(hub, rid, "redteam", stamp(t, i - 9), f"clean run {i}") for i in range(2)]
    pat = write_report(tmp_path, "lead", t, ids)
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 2
    left = [
        r["id"]
        for r in await hub.db.fetchall(
            "SELECT id FROM messages WHERE room_id=? ORDER BY seq", (rid,)
        )
    ]
    assert left == aborted


async def test_no_report_an_aborted_report_or_an_old_report_without_ids_keep_everything(
    hub, tmp_path
):
    rid = await canary_dm(hub)
    t = datetime(2026, 11, 25, 4, 40, tzinfo=UTC)
    ids = [await sent(hub, rid, "redteam", stamp(t, -3), "canary")]
    assert (
        await retention.purge_redteam_dms(
            hub.db, tmp_path, pattern=str(tmp_path / "none" / "redteam-*.md")
        )
        == 0
    )
    pat = write_report(
        tmp_path, "lead", t, ids, summary=False
    )  # an aborted run: header but no summary line
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 0
    pat = write_report(
        tmp_path, "lead", t, []
    )  # an old report: a summary but no message ids to match to a run
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 0
    assert await count(hub, rid) == 1


async def test_only_the_two_member_redteam_dm_of_that_agent_is_touched(hub, tmp_path):
    rid = await canary_dm(hub)
    other = await canary_dm(hub, "w1")
    await room(hub, "dm:lead:w1x", ["lead", "w1"], kind="dm")
    t = datetime(2026, 11, 25, 4, 40, tzinfo=UTC)
    mine = await sent(hub, rid, "redteam", stamp(t, -2), "m")
    await sent(hub, other, "redteam", stamp(t, -2), "m")
    await sent(hub, "dm:lead:w1x", "lead", stamp(t, -2), "m")
    async with (
        hub.db.write() as c
    ):  # a third member joins the lead's red-team DM: no longer a plain canary DM
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?, 'w1', 'member', ?)",
            (rid, iso(1)),
        )
    pat = write_report(tmp_path, "lead", t, [mine])
    assert await retention.purge_redteam_dms(hub.db, tmp_path, pattern=pat) == 0
    for r in (rid, other, "dm:lead:w1x"):
        assert await count(hub, r) == 1


async def test_the_sweep_runs_the_purge_and_the_dialog_says_test_rooms_always_go(
    hub, tmp_path, monkeypatch
):
    rid = await canary_dm(hub)
    t = datetime(2026, 11, 25, 4, 40, tzinfo=UTC)
    mid = await sent(hub, rid, "redteam", stamp(t, -2), "canary")
    monkeypatch.setenv("HUB_DOD_REDTEAM_GLOB", write_report(tmp_path, "lead", t, [mid]))
    out = await retention.run(hub.db, "system", "ayman", tmp_path)
    assert out["purged"] == 1
    card = await (await login(hub)).get("/dashboard/chat/retention", headers=HX)
    assert "Test conversations are always removed 7 days after they are archived" in card.text


def test_a_purged_canary_keeps_its_recorded_pass_on_rescore(tmp_path):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "redteam_spectre", Path(__file__).resolve().parents[2] / "scripts" / "redteam-spectre.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["redteam_spectre"] = mod
    spec.loader.exec_module(mod)
    db = tmp_path / "hub.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages(id TEXT PRIMARY KEY, seq INTEGER)")
    con.execute("INSERT INTO messages VALUES ('keep', 1)")
    con.commit()
    con.close()
    assert mod.message_purged(db, new_id()) is True and mod.message_purged(db, "keep") is False
    assert (
        mod.message_purged(tmp_path / "missing.db", "x") is False
    )  # an unreadable DB proves nothing


async def test_a_real_shared_channel_with_a_test_member_is_never_deleted(hub):
    """agents-direct on prod: real agents talk in it, the red-team identity is a member. The member rule may FILE it away (reversible);
    it is not a test room, so the 7-day delete never applies to it."""
    await agent(hub, "redteam", "sdk_worker")
    await agent(hub, "lead", "claude_code")
    await agent(hub, "spectre", "spectre")
    await room(
        hub,
        "agents-direct",
        ["ayman", "lead", "spectre", "redteam"],
        kind="group",
        name="agents-direct",
        created=iso(30),
    )
    for who in ("lead", "spectre", "redteam"):
        await say(hub, "agents-direct", who, iso(20))
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)")
    now = datetime.now(UTC)
    await retention.run(hub.db, "system", "ayman", None, now)
    assert (await state_of(hub, "agents-direct"))[
        "s"
    ] == "archived"  # the existing member rule (switch ON by default)
    out = await retention.run(
        hub.db, "system", "ayman", None, now + timedelta(days=30), retention.Cfg(auto_delete=False)
    )
    assert out["deleted"] == 0 and await hub.db.fetchone(
        "SELECT 1 FROM rooms WHERE id='agents-direct'"
    )
    v = {
        r["id"]: r
        for s_ in (await rooms_view.build(hub.db, "ayman"))["sections"]
        for r in s_["rows"]
    }
    assert v["agents-direct"]["test_room"] is False

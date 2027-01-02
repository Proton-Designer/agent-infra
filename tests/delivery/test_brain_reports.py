"""What the Brain's indexer reports reaches the librarian's trigger and Ayman without any room: through the real hub, with the
indexer's own identity, as the request in docs/runbooks/brain-hub.md says it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from brain.events import HubEvents
from hub.console import home
from hub.console import service as console
from hub.delivery import brain_notices
from hub.delivery import librarian as lib
from hub.delivery.librarian_gate import Gate
from hub.messages import attention, system_posts
from hub_teams import librarian_gate_log
from tests.auth.conftest import Hub
from tests.console.test_home import fake_probe, owner
from tests.delivery.test_librarian import T0, dms, make_librarian, reset_clock

SCOPES = ["hub:read", "hub:send"]


async def report(h: Hub, token: str, path: str = "changes", **body):
    return await h.client.post(f"/v1/brain/{path}", headers=h.h(token), json=body)


async def check(h: Hub, minutes: float, gate: Gate | None = None):
    return await lib.check_librarian(
        h.db, None, clock=lambda: T0 + timedelta(minutes=minutes), gate=gate
    )


async def test_changed_notes_wake_the_librarian_once(hub: Hub):
    await make_librarian(hub)
    await reset_clock(hub, T0)
    token = await hub.make("brain-indexer", scopes=SCOPES)
    r = await report(hub, token, created=4, updated=3, deleted=9)
    assert r.status_code == 200 and r.json() == {"counted": 7, "waiting": 7}
    assert await check(hub, 5) is None  # fewer than ten, and no four hours yet
    assert (await report(hub, token, updated=4)).json()["waiting"] == 11
    text = await check(hub, 10)
    assert text is not None and "11 notes changed" in text and await dms(hub) == [text]
    assert await check(hub, 15) is None  # counted once
    await report(hub, token, updated=1)
    assert "1 notes changed" in str(await check(hub, 10 + 4 * 60))


async def test_a_report_during_a_pass_is_kept_for_the_next(hub: Hub, monkeypatch):
    await make_librarian(hub)
    await reset_clock(hub, T0)
    await lib.add_changes(hub.db, 12, T0)
    real = hub.db.fetchone

    async def late(sql, *args):
        if "FROM agents" in sql:  # after the counting, before the pass is written
            monkeypatch.setattr(hub.db, "fetchone", real)
            await lib.add_changes(hub.db, 5, T0)
        return await real(sql, *args)

    monkeypatch.setattr(hub.db, "fetchone", late)
    assert "12 notes changed" in str(await check(hub, 1))
    kept = await hub.db.fetchone("SELECT value FROM hub_state WHERE key=?", (lib.CHANGES_KEY,))
    assert kept is not None and kept["value"] == "5"


async def test_the_pass_stays_owed_while_there_is_no_librarian(hub: Hub):
    await reset_clock(hub, T0)
    await lib.add_changes(hub.db, 12, T0)
    assert await check(hub, 1) is None
    await make_librarian(hub)
    assert "12 notes changed" in str(await check(hub, 2))


async def test_the_gate_sees_them_and_says_when_the_indexer_was_last_heard(hub: Hub, tmp_path):
    await make_librarian(hub)
    gate = Gate(tmp_path / "usage.json", tmp_path / "gate.json")
    await check(hub, 0, gate)
    await lib.add_changes(hub.db, 3, T0)
    await check(hub, 5, gate)
    first, then = [r["reason"] for r in librarian_gate_log.read(gate.log_file)]
    assert first == "no work: the indexer's report is switched off or has never come"
    assert then == "no usage data"  # it got past "no work"


@pytest.mark.parametrize("kind,rings", [("auth_expired", True), ("polling_failed", False)])
async def test_the_brains_two_alarms_reach_ayman_once_per_outage(
    hub: Hub, monkeypatch, kind, rings
):
    monkeypatch.setattr(attention, "ON", True)
    token = await hub.make("brain-indexer", scopes=SCOPES)
    for posted in (True, False):  # the indexer says it every hour while it lasts
        r = await report(hub, token, "notices", kind=kind, value=3)
        assert r.status_code == 200 and r.json()["posted"] is posted, r.text
    [row] = await hub.db.fetchall(
        "SELECT m.seq, m.room_id, m.body, a.cls, a.source FROM messages m JOIN attention_items a ON a.seq=m.seq"
    )
    assert row["room_id"] == system_posts.OWNER_ROOM and row["body"].startswith("Brain: ")
    assert (row["cls"] == attention.INTERRUPT) is rings
    assert row["source"] is None  # his quiet hours and the day's budget hold for it
    async with hub.db.write() as c:  # days later it still lasts: not said again
        data = json.dumps({"alert": f"brain:{kind}:2026-01-01", "open": 1})
        await c.execute("UPDATE messages SET data=? WHERE seq=?", (data, row["seq"]))
    assert (await report(hub, token, "notices", kind=kind, value=9)).json()["posted"] is False


@pytest.mark.parametrize(
    "kind,words", [("graph_emptied", "holds no note, though 120 files"), ("graph_rebuilt", "holds 120 notes again")]
)  # fmt: skip
async def test_an_emptied_graph_is_told_once_a_week_and_never_rings(hub: Hub, monkeypatch, kind, words):  # fmt: skip
    monkeypatch.setattr(attention, "ON", True)
    token = await hub.make("brain-indexer", scopes=SCOPES)
    for posted in (True, False):
        r = await report(hub, token, "notices", kind=kind, value=120)
        assert r.status_code == 200 and r.json()["posted"] is posted, r.text
    [row] = await hub.db.fetchall("SELECT m.body, a.cls FROM messages m JOIN attention_items a ON a.seq=m.seq")  # fmt: skip
    assert words in row["body"] and row["cls"] != attention.INTERRUPT


async def under_needs_you(h: Hub) -> list[str]:
    """The Brain's lines in both readers of Needs you."""
    h.app.state.console_probe = fake_probe()
    page = await home.build(h.db, h.app.state, owner())
    older = await console.needs_you(h.db, h.app.state, "ayman")
    return [
        line
        for line in [i["summary"] for i in page["needs"]["items"]]
        + [i.get("text", "") for i in older]
        if line.startswith("Brain:")
    ]


async def test_an_expired_sign_in_stays_on_home_until_it_is_over(hub: Hub, monkeypatch):
    monkeypatch.setattr(attention, "ON", True)
    token = await hub.make("brain-indexer", scopes=SCOPES)
    idle = await report(hub, token, "notices", kind="recovered", value=0)
    assert idle.json()["posted"] is False  # nothing was open: nothing said
    await report(hub, token, "notices", kind="auth_expired", value=1)
    async with hub.db.write() as c:  # three days old: past what Home shows of ordinary notices
        await c.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z'")
    lines = await under_needs_you(hub)
    assert len(lines) == 2 and all("Google refused its sign-in" in line for line in lines)

    async def fails_again() -> bool:
        return (await report(hub, token, "notices", kind="auth_expired", value=1)).json()["posted"]

    await report(hub, token, "notices", kind="recovered", value=0)
    assert await under_needs_you(hub) == []  # at once
    assert (
        await fails_again() is False
    )  # told just now, and no all-clear since: back on Home in silence
    assert len(await under_needs_you(hub)) == 2
    now = datetime.now(UTC)
    await report(hub, token, "notices", kind="recovered", value=0)
    for late in (0, 14, 16, 20):  # the all-clear comes once it has lasted
        await brain_notices.sweep(hub.db, None, now + timedelta(minutes=late))
        n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages")
        assert n is not None and n["n"] == (1 if late < 15 else 2)
    over = await hub.db.fetchone("SELECT body FROM messages ORDER BY seq DESC LIMIT 1")
    assert over is not None and over["body"].startswith("Brain: indexing works again.")
    async with hub.db.write() as c:  # an hour passes
        await c.execute("UPDATE hub_state SET value=json_set(value,'$.at',json_extract(value,'$.at')-3600,'$.cleared',json_extract(value,'$.cleared')-3600) WHERE key='told:brain:auth_expired'")  # fmt: skip
    assert await fails_again() is True  # he was told that it works: this is news


async def test_the_indexers_own_client_already_makes_the_alarms_request(hub: Hub, tmp_path):
    token_file = tmp_path / "token"
    token_file.write_text(await hub.make("brain-indexer", scopes=SCOPES))
    token_file.chmod(0o600)
    events = HubEvents("http://test", str(token_file), hub.client)
    assert await events.notice("auth_expired", {"value": 1}, []) is True


async def test_only_the_indexer_and_only_counts(hub: Hub):
    other = await hub.make("librarian-2", scopes=SCOPES)
    assert (await report(hub, other, created=50)).status_code == 403
    assert (await report(hub, hub.admin, created=50)).status_code == 403
    token = await hub.make("brain-indexer", scopes=SCOPES)
    for bad in (-1, 10**9, "many"):
        assert (await report(hub, token, created=bad)).status_code == 422
    for _ in range(3):
        waiting = (await report(hub, token, created=lib.MAX_COUNT_PER_LINE)).json()["waiting"]
    assert waiting == lib.MAX_COUNT_PER_LINE

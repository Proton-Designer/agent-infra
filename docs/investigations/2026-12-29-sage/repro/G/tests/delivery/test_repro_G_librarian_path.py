"""Item 20. Facts on current main (PASS = the defect is there as described). Real paths, no row written by hand."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx

from brain.alerts import Alerts
from brain.events import HubEvents
from hub.agents import service
from hub.delivery import librarian as lib
from hub.delivery.librarian_gate import Gate
from hub_teams import librarian_gate_log
from tests.auth.conftest import Hub
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import make_team

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


async def _indexer(h: Hub, tmp_path) -> tuple[HubEvents, list[int]]:
    """The production indexer's own class, its own identity, its own token file, against the real hub app."""
    token = await h.make("brain-indexer", scopes=["hub:read", "hub:send"])
    f = tmp_path / "tok"
    f.write_text(token)
    f.chmod(0o600)
    codes: list[int] = []

    async def seen(r: httpx.Response) -> None:
        codes.append(r.status_code)

    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app), base_url="http://test", event_hooks={"response": [seen]}
    )
    return HubEvents("http://test", str(f), client), codes


async def _librarian(h: Hub) -> None:
    await service.create_permanent(
        h.db, "test", id="librarian", kind="claude_code", tier="local", scopes=["hub:read", "hub:send"]
    )


async def _to_librarian(h: Hub) -> list[str]:
    rows = await h.db.fetchall(
        "SELECT body FROM messages WHERE sender_id != 'librarian' AND (room_id LIKE 'dm:%librarian%' OR"
        " room_id IN ('room-brain-inbox','room-brain-updates'))"
    )
    return [r["body"] for r in rows]


async def test_fifty_changed_notes_never_wake_the_librarian(hub: Hub, tmp_path):
    await _librarian(hub)
    events, codes = await _indexer(hub, tmp_path)
    await events.batch_summary(30, 20, 0)
    assert codes == [403]  # refused, only a log line on the Mini
    for days in (0.2, 1, 7, 34):
        assert await lib.check_librarian(hub.db, None, clock=lambda d=days: T0 + timedelta(days=d)) is None
    assert await _to_librarian(hub) == []
    await events.close()


async def test_with_the_gate_on_it_says_no_work_for_ever(hub: Hub, tmp_path):
    await _librarian(hub)
    events, _ = await _indexer(hub, tmp_path)
    await events.batch_summary(30, 20, 0)
    gate = Gate(tmp_path / "usage.json", tmp_path / "gate.json")
    assert await lib.check_librarian(hub.db, None, clock=lambda: T0, gate=gate) is None
    [row] = librarian_gate_log.read(gate.log_file)
    assert row["reason"].startswith("no work: no note changed")  # a wrong statement: 50 changed
    await events.close()


async def test_the_brains_own_failure_alerts_are_refused_too(hub: Hub, tmp_path):
    events, codes = await _indexer(hub, tmp_path)
    alerts = Alerts(events)
    await alerts.auth_expired()  # "Indexing is stopped; run brain auth"
    await alerts.poll_failed("DriveError 500", 3)
    assert codes == [403, 403]
    n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages WHERE sender_id='brain-indexer'")
    assert n["n"] == 0
    await events.close()


async def test_if_the_post_were_let_in_the_trigger_works(hub: Hub, tmp_path):
    """Isolation: membership of one room is the only thing missing."""
    await _librarian(hub)
    events, codes = await _indexer(hub, tmp_path)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at, notify)"
            " VALUES ('room-brain-updates','brain-indexer','member','2027-01-01T00:00:00Z','none')"
        )
    await events.batch_summary(30, 20, 0)
    assert codes == [201] or codes == [200]
    assert await lib.check_librarian(hub.db, None, clock=lambda: T0 + timedelta(days=9)) is not None
    await events.close()


async def test_finished_team_work_asks_nobody_for_a_note(hub: Hub):
    await _librarian(hub)
    t = await make_team(hub)  # a new project's team
    k = (await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Ship the billing page", "spec": "x"})).json()
    k = k.get("id") or k["task"]["id"]
    await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "in_progress"})
    r = await t.call("e1", "PUT", f"/v1/tasks/{k}/stage", json={"stage": "complete"})
    stage = await hub.db.fetchone("SELECT * FROM tasks WHERE message_id=?", (k,))
    assert "complete" in json.dumps(dict(stage)), r.text
    assert await _to_librarian(hub) == []


# ruff: noqa
"""Item 12, cards: a card whose holder rightly waits must not be called forgotten. Real sweep, real agent-job queue."""
import asyncio, json, os, subprocess, sys, time
from datetime import UTC, datetime, timedelta
from pathlib import Path
import pytest
from hub.teams import ask_owner, forgotten
from tests.delivery.conftest import hub  # noqa
from tests.teams.test_card_truth_c import dms, put
from tests.teams.test_truth import E1, card, repo, setup  # noqa

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parents[2]


async def quiet_card(hub, repo, title="work"):
    """In progress; its holder's turn has ended and it has shown no life for 9 h (the wait of 27 Dec)."""
    team = await setup(hub, repo)
    t = await card(hub, team, title, "in_progress")
    return team, t


NINE = timedelta(hours=9)


async def flagged(hub, t):
    now = datetime.now(UTC) + NINE  # every sign of life so far is then 9 h old
    await forgotten.sweep(hub.db, None, now)
    return [d["body"] for d in await dms(hub, "forgotten_card") if t in d["body"]]


async def test_control_a_card_nobody_works_on_is_flagged(hub, repo):
    _, t = await quiet_card(hub, repo)
    assert len(await flagged(hub, t)) == 1


async def test_a_card_whose_tests_are_held_in_the_queue_is_not_forgotten(hub, repo, tmp_path, monkeypatch):
    _, t = await quiet_card(hub, repo)
    (tmp_path / "p").write_text("2")  # memory pressure, as on 24-27 Dec: nothing starts
    env = {**os.environ, "AGENT_JOBS_DIR": str(tmp_path / "jobs"), "AGENT_JOBS_PRESSURE_FILE": str(tmp_path / "p"), "AGENT_TEAM_AGENT": E1}
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    p = subprocess.Popen([sys.executable, str(ROOT / "hub_teams/jobs.py"), "test", "--", "true"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        await asyncio.sleep(2)
        st = json.loads(subprocess.run([sys.executable, str(ROOT / "hub_teams/jobs.py"), "status", "--json"], env=env, capture_output=True, text=True).stdout)
        q = st["heavy"]["queued"]
        assert [x["who"] for x in q] == [E1], st           # the host knows who waits
        assert "card" not in q[0] and "task" not in q[0]     # but not for which card
        assert not (tmp_path / "jobs/waits.jsonl").exists()  # the one file the hub reads is written when a job ENDS
        said = await flagged(hub, t)
    finally:
        p.terminate(); p.wait()
    assert said == [], said


async def test_a_card_waiting_for_his_answer_to_a_question_is_not_forgotten(hub, repo, monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)
    _, t = await quiet_card(hub, repo)
    ctx = type("C", (), {"agent_id": E1, "tier": "local", "scopes": frozenset({"hub:send"}), "kind": "claude_code"})()
    await ask_owner.create(hub.db, hub.app.state, ctx, "which db?", ["pg", "sqlite"], "pg", ask_owner.MAX_MINUTES)
    assert await flagged(hub, t) == []


async def test_a_card_of_a_paused_team_is_not_forgotten(hub, repo):
    _, t = await quiet_card(hub, repo)
    await put(hub, "UPDATE teams SET status='paused' WHERE id='kg2'")
    assert await flagged(hub, t) == []


async def test_a_card_held_while_the_whole_hub_is_paused_is_not_forgotten(hub, repo):
    from hub.limits.manager import Limits
    _, t = await quiet_card(hub, repo)
    await put(hub, "INSERT INTO hub_state(key, value, updated_at) VALUES ('paused','1','t') ON CONFLICT(key) DO UPDATE SET value='1'")
    if not await Limits.is_paused(hub.db):
        pytest.skip("pause key differs")
    assert await flagged(hub, t) == []


async def test_a_card_of_a_rate_limited_agent_is_not_forgotten(hub, repo):
    _, t = await quiet_card(hub, repo)
    until = (datetime.now(UTC) + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    cols = [r["name"] for r in await hub.db.fetchall("SELECT name FROM pragma_table_info('quota_holds')")]
    vals = {"agent_id": E1, "seq": 1, "message_id": "m", "release_at": until, "held_at": until, "created_at": until, "window": "5h", "reason": "x", "sender_id": "x", "room_id": "x"}
    use = [c for c in cols if c in vals]
    await put(hub, f"INSERT INTO quota_holds({','.join(use)}) VALUES ({','.join('?' * len(use))})", *[vals[c] for c in use])
    assert await flagged(hub, t) == []


async def test_what_the_reminder_asks_for_can_be_done(hub, repo):
    """The reminder says "say what it waits for (block it)": a card can be blocked on an agent, a team or him, never on a queue,
    another card, a machine, a date or a limit."""
    team, t = await quiet_card(hub, repo)
    got = {}
    for kind, on in (("job", "test"), ("card", t), ("machine", "mini"), ("time", "2027-01-01")):
        got[kind] = (await team.call("e1", "POST", f"/v1/tasks/{t}/block", json={"on_kind": kind, "on_id": on, "reason": "waits"})).status_code
    assert set(got.values()) <= {200, 201}, got


async def test_a_parent_card_whose_child_is_being_worked_on_is_not_forgotten(hub, repo):
    team, t = await quiet_card(hub, repo, "epic")
    child = await card(hub, team, "part one", "in_progress")
    await put(hub, "UPDATE tasks SET parent_id=? WHERE message_id=?", t, child)
    await put(hub, "UPDATE tasks SET updated_at='2099-01-01T00:00:00.000Z', assignee_id='kg2-engineer-2' WHERE message_id=?", child)
    assert await flagged(hub, t) == []


async def test_a_card_blocked_on_somebody_is_not_flagged(hub, repo):
    """Control: the only wait the reminder knows."""
    team, t = await quiet_card(hub, repo)
    assert (await team.call("e1", "POST", f"/v1/tasks/{t}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "key"})).status_code < 300
    assert await flagged(hub, t) == []


async def test_a_progress_note_only_buys_three_hours(hub, repo):
    """The way round it today: a note resets the clock, so a 9 h wait needs three of them."""
    team, t = await quiet_card(hub, repo)
    r = await team.call("e1", "PUT", f"/v1/tasks/{t}", json={"state": "working", "note": "tests are queued"})
    assert r.status_code < 300, r.text
    now = datetime.now(UTC)
    assert [x["id"] for x in await forgotten.scan(hub.db, now + timedelta(hours=2, minutes=59))] == []
    assert [x["id"] for x in await forgotten.scan(hub.db, now + timedelta(hours=3, minutes=1))] == [t]

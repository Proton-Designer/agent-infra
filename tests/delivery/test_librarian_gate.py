"""TASK-227: the librarian quota gate. With nothing to do it never fires; each condition alone stops a pass; every decision is
logged and `brain doctor` shows the last ten; off is the old timer."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from brain import doctor
from hub.app import librarian_gate_of
from hub.config import Settings
from hub.db import migrate as mig
from hub.delivery import librarian as lib
from hub.delivery.librarian_gate import Gate
from hub_teams import librarian_gate_log
from tests.auth.conftest import Hub
from tests.delivery.test_librarian import T0, make_librarian, post_updates, reset_clock


def usage(path: Path, at: datetime, five: float = 10, week: float = 20) -> None:
    path.write_text(json.dumps({"captured_at": int(at.timestamp()), "rate_limits": {
        "five_hour": {"used_percentage": five}, "seven_day": {"used_percentage": week}}}))  # fmt: skip


async def ready(hub: Hub, tmp_path: Path) -> Gate:
    await mig.seed(hub.db)
    await make_librarian(hub)
    await reset_clock(hub, T0 - timedelta(hours=1))
    return Gate(tmp_path / "usage.json", tmp_path / "gate.json")


async def check(hub: Hub, gate: Gate, now: datetime):
    return await lib.check_librarian(hub.db, None, clock=lambda: now, gate=gate)


def reasons(gate: Gate) -> list[str]:
    return [r["reason"] for r in librarian_gate_log.read(gate.log_file)]


async def test_with_no_work_it_never_fires_in_a_week(hub: Hub, tmp_path):
    gate = await ready(hub, tmp_path)
    for step in range(7 * 24 * 4):  # every 15 minutes for seven days, quota fine and Ayman away
        now = T0 + timedelta(minutes=15 * step)
        usage(gate.usage_file, now)
        assert await check(hub, gate, now) is None
    rows = librarian_gate_log.read(gate.log_file)
    assert len(rows) == 1 and rows[0]["decision"] == "skipped" and rows[0]["times"] == 672
    assert rows[0]["reason"].startswith("no work")


async def test_each_condition_alone_stops_a_pass_and_all_together_run_it(hub: Hub, tmp_path):
    gate = await ready(hub, tmp_path)
    await post_updates(hub, "indexer: 3 created, 0 updated, 0 deleted")
    now = T0
    assert await check(hub, gate, now) is None and reasons(gate)[-1] == "no usage data"
    usage(gate.usage_file, now - timedelta(hours=2))
    assert await check(hub, gate, now) is None and reasons(gate)[-1] == "usage data is stale"
    usage(gate.usage_file, now, five=60)
    assert await check(hub, gate, now) is None and reasons(gate)[-1].startswith(
        "5-hour quota at 60%"
    )
    usage(gate.usage_file, now, five=59, week=75)
    assert await check(hub, gate, now) is None and reasons(gate)[-1].startswith(
        "weekly quota at 75%"
    )
    usage(gate.usage_file, now, five=59, week=74)
    async with hub.db.write() as c:  # Ayman did something half an hour ago
        await c.execute("INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES ('a1',?, 'ayman', 'console.post', 'r', '{}')",
                        (lib._ts(now - timedelta(minutes=30)),))  # fmt: skip
    assert (
        await check(hub, gate, now) is None
        and reasons(gate)[-1] == "Ayman was active in the last hour"
    )
    now += timedelta(minutes=31)
    usage(gate.usage_file, now)
    async with hub.db.write() as c:
        await c.execute("INSERT INTO presence(agent_id, status, heartbeat_at, connected) VALUES ('librarian','busy',?,1)"
                        " ON CONFLICT(agent_id) DO UPDATE SET status='busy', heartbeat_at=excluded.heartbeat_at", (lib._ts(now),))  # fmt: skip
    assert await check(hub, gate, now) is None and reasons(gate)[-1] == "the librarian is busy"
    async with hub.db.write() as c:
        await c.execute("UPDATE presence SET status='idle' WHERE agent_id='librarian'")
    sent = await check(hub, gate, now)
    assert sent and sent.startswith("review pass due (3 notes changed")
    assert librarian_gate_log.read(gate.log_file)[-1]["decision"] == "ran"
    # more work arrives while that pass is still unread: wait for it
    await post_updates(hub, "indexer: 1 created, 0 updated, 0 deleted")
    now += timedelta(minutes=5)
    assert (
        await check(hub, gate, now) is None
        and reasons(gate)[-1] == "the previous pass has not been picked up"
    )


async def test_doctor_shows_the_last_ten_decisions_and_off_is_the_old_timer(
    hub: Hub, tmp_path, monkeypatch
):
    gate = await ready(hub, tmp_path)
    librarian_gate_log.write(
        gate.log_file,
        [{"at": f"t{i}", "decision": "skipped", "reason": f"r{i}", "times": 1} for i in range(14)],
    )
    monkeypatch.setenv("HUB_LIBRARIAN_GATE_LOG", str(gate.log_file))
    data = doctor.report(str(tmp_path / "absent.db"))
    assert [r["reason"] for r in data["librarian_gate"]] == [f"r{i}" for i in range(4, 14)]
    assert "librarian gate, last decisions:" in doctor.table(
        data
    ) and "t13 skipped: r13" in doctor.table(data)
    assert librarian_gate_of(Settings(_env_file=None)) is None  # type: ignore[call-arg]
    on = librarian_gate_of(Settings(_env_file=None, librarian_gate=True))  # type: ignore[call-arg]
    assert on is not None and on.stale_s == 3600
    # without a gate: four hours and a change are enough, whatever the quota says
    await post_updates(hub, "indexer: 1 created, 0 updated, 0 deleted")
    await reset_clock(hub, T0 - timedelta(hours=5))
    assert await lib.check_librarian(hub.db, None, clock=lambda: T0)

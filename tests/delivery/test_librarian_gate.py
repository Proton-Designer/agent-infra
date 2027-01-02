"""TASK-227: the librarian quota gate. With nothing to do it never fires; each condition alone stops a pass; every decision is
logged and `brain doctor` shows the last ten; off is the old timer."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from brain import doctor
from hub.app import librarian_gate_of
from hub.config import Settings
from hub.db import migrate as mig
from hub.delivery import librarian as lib
from hub.delivery.librarian_gate import NEVER_REPORTED, Gate, quota_block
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
    # no report of the indexer has ever come: said once, not counted 672 times
    assert [(r["decision"], r["reason"], r["times"]) for r in rows] == [
        ("skipped", NEVER_REPORTED, 1)
    ]
    await lib.add_changes(hub.db, 0, T0)  # a report has come: "no work" is counted as before
    for minutes in (15, 30):
        assert await check(hub, gate, T0 + timedelta(days=8, minutes=minutes)) is None
    said = librarian_gate_log.read(gate.log_file)[-1]
    assert said["reason"].startswith("no work: no changed note") and said["times"] == 2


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


def reading(path: Path, at: datetime, five=None, week=None, five_resets=None, week_resets=None):
    windows = {"five_hour": (five, five_resets), "seven_day": (week, week_resets)}
    limits = {
        name: {"used_percentage": pct, **({} if end is None else {"resets_at": end.timestamp()})}
        for name, (pct, end) in windows.items()
        if pct is not None
    }
    path.write_text(json.dumps({"captured_at": at.timestamp(), "rate_limits": limits}))


def ago(**kw) -> datetime:
    return T0 - timedelta(**kw)


def ahead(**kw) -> datetime:
    return T0 + timedelta(**kw)


WEEK = {"week_resets": ahead(days=3)}


@pytest.mark.parametrize(
    "kw,why",
    [
        # old, but its 5-hour window is still open: the figures are the least that is used
        (dict(at=ago(hours=3), five=59, week=74, five_resets=ahead(hours=1), **WEEK), None),
        (
            dict(at=ago(hours=3), five=60, week=10, five_resets=ahead(hours=1), **WEEK),
            "5-hour quota at 60%",
        ),
        (
            dict(at=ago(hours=3), five=10, week=75, five_resets=ahead(hours=1), **WEEK),
            "weekly quota at 75%",
        ),
        (dict(at=ago(hours=3), five=10, five_resets=ahead(hours=1)), "weekly quota not reported"),
        # that window has ended and nobody was answered since: one pass on the weekly figure
        (dict(at=ago(hours=3), five=99, week=21, five_resets=ago(minutes=1), **WEEK), None),
        (dict(at=ago(hours=12), week=21, **WEEK), None),
        (dict(at=ago(hours=12), week=75, **WEEK), "weekly quota at 75%"),
        # both windows of the last reading are over: last week's figure says nothing, one pass brings this week's
        (dict(at=ago(hours=12), week=99, week_resets=ago(minutes=1)), None),
        (
            dict(
                at=ago(days=8), five=99, week=99, five_resets=ago(days=7), week_resets=ago(days=1)
            ),
            None,
        ),
        (dict(at=ago(hours=12), five=10, five_resets=ago(hours=8)), "weekly quota not reported"),
        # no 5-hour figure and a window that may still run: not known is not room to spare
        (dict(at=ago(minutes=1), week=21, **WEEK), "5-hour quota not reported"),
        (dict(at=ago(hours=4), week=21, **WEEK), "5-hour quota not reported"),
        # a figure with no reset time says nothing once it is old
        (dict(at=ago(hours=2), five=10, week=10), "usage data is stale"),
        (dict(at=ago(minutes=1)), "no usage data"),
    ],
)
def test_old_figures_neither_stick_the_librarian_nor_let_it_run_blind(
    tmp_path, monkeypatch, kw, why
):
    monkeypatch.setenv("CLAUDE_ACCOUNTS_FILE", str(tmp_path / "none"))
    gate = Gate(tmp_path / "usage.json", tmp_path / "gate.json")
    assert quota_block(gate, T0) == "no usage data"  # no reading at all stays no
    reading(gate.usage_file, **kw)
    got = quota_block(gate, T0)
    assert got is None if why is None else got is not None and got.startswith(why), got


async def test_at_most_four_passes_in_a_day(hub: Hub, tmp_path):
    gate = await ready(hub, tmp_path)
    await lib.add_changes(hub.db, 1, T0)
    usage(gate.usage_file, T0)
    async with hub.db.write() as c:
        for n in range(4):
            await c.execute(
                "INSERT INTO audit_log(id, at, action) VALUES (?, ?, 'librarian.pass_due')",
                (f"01PASS{n:020}", lib._ts(T0 - timedelta(hours=n + 2))),  # noqa: SLF001
            )
    assert await check(hub, gate, T0) is None
    assert reasons(gate)[-1] == "4 passes in the last 24 hours already (at most 4)"
    later = T0 + timedelta(hours=23)
    usage(gate.usage_file, later)
    assert await check(hub, gate, later) is not None  # the day has moved on

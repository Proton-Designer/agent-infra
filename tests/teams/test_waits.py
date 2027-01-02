# ruff: noqa: F811
"""A card is not forgotten while its holder rightly waits (hub.teams.waits): every wait the hub already knows, on the real sweeps, with a
real agent-job queue. And once a wait is overdue, or has ended and the card was left lying, the lead is told, and told which one."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.auth.tokens import in_seconds
from hub.limits.manager import Limits
from hub.teams import ask_owner, forgotten, truth, waits
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_card_lists import block, move
from tests.teams.test_card_truth_c import dms, put
from tests.teams.test_truth import E1, card, repo, setup  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
E2, NINE = "kg2-engineer-2", timedelta(hours=9)


@pytest.fixture(autouse=True)
def _own_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(ask_owner, "ON", True)


async def told(hub, k: str, later: timedelta = NINE) -> list[str]:
    """Every sign of life so far is `later` old: what the lead is sent about this card."""
    await forgotten.sweep(hub.db, None, datetime.now(UTC) + later)
    return [d["body"] for kind in ("forgotten_card", "stale_active_cards", "review_waiting") for d in await dms(hub, kind) if k in d["body"]]  # fmt: skip


async def ask(hub, who=E1, minutes=ask_owner.MAX_MINUTES) -> str:
    ctx: Any = type("C", (), {"agent_id": who, "tier": "local", "scopes": frozenset({"hub:send"}), "kind": "claude_code"})()  # fmt: skip
    got = await ask_owner.create(hub.db, hub.app.state, ctx, "which db?", ["pg", "sqlite"], "pg", minutes)  # fmt: skip
    return got["ask_id"]


async def hold(hub, who=E1, hours=12) -> None:
    await put(
        hub,
        "INSERT INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at) VALUES (?,1,'m','x',?,?)",
        who, in_seconds(hours * 3600), in_seconds(0),
    )  # fmt: skip


async def limited(hub, who=E1, hours=12) -> None:
    await put(
        hub,
        "INSERT INTO agent_usage(agent_id, five_hour_pct, five_hour_resets_at, captured_at) VALUES (?,100,?,?)",
        who, in_seconds(hours * 3600), in_seconds(0),
    )  # fmt: skip


async def pause_team(hub) -> None:
    await put(hub, "UPDATE teams SET status='paused' WHERE id='kg2'")


async def pause_hub(hub) -> None:
    await Limits.set_paused(hub.db, "ayman", True)


def ticket(
    tmp_path, kind: str, who: str, pid: int | None = None, since: float = 0, lane: str = "test"
) -> None:
    """What agent-job itself writes: a queue ticket or the note of the job that holds the lane."""
    d = tmp_path / "jobs"
    pid = os.getpid() if pid is None else pid
    entry = {"who": who, "lane": lane, "what": "pytest", "pid": pid, "since": datetime.now(UTC).timestamp() - since}  # fmt: skip
    slot = "drill" if lane == "drill" else "heavy"
    path = d / f"{slot}.queue" / f"{1:020d}.{pid}" if kind == "queued" else d / f"{slot}.holder"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entry))


def test_a_wait_in_the_drill_lane_is_called_a_drill(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    ticket(tmp_path, "queued", E1, lane="drill")
    assert waits.jobs()[E1].what.startswith("a drill job, queued since")


async def test_control_a_card_nobody_works_on_is_told_of(hub, repo):
    k = await card(hub, await setup(hub, repo), "Left lying", "in_progress")
    assert len(await told(hub, k)) == 1


@pytest.mark.parametrize(
    "why", ["ask", "hold", "limited", "team paused", "hub paused", "child", "queued", "running"]
)
async def test_a_card_whose_holder_waits_is_not_forgotten(hub, repo, tmp_path, why):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits", "in_progress")
    if why == "ask":
        await ask(hub)
    elif why == "hold":
        await hold(hub)
    elif why == "limited":
        await limited(hub)
    elif why == "team paused":
        await pause_team(hub)
    elif why == "hub paused":
        await pause_hub(hub)
    elif why == "child":
        child = await card(hub, t, "part one", "in_progress")
        await put(
            hub, "UPDATE tasks SET parent_id=?, assignee_id=? WHERE message_id=?", k, E2, child
        )
    else:
        ticket(tmp_path, why, E1)
    assert await told(hub, k) == []
    assert k not in [x["id"] for x in await truth.stale(hub.db, datetime.now(UTC) + NINE)]


async def test_a_job_held_in_the_real_queue_is_seen_and_the_queue_is_left_as_it_was(
    hub, repo, tmp_path
):
    k = await card(hub, await setup(hub, repo), "Tests held", "in_progress")
    (tmp_path / "p").write_text("2")  # memory pressure, as on 24-27 Dec: nothing starts
    env = {**os.environ, "AGENT_JOBS_PRESSURE_FILE": str(tmp_path / "p"), "AGENT_TEAM_AGENT": E1}
    p = subprocess.Popen(  # noqa: ASYNC220 (it only starts it)
        [sys.executable, str(ROOT / "hub_teams/jobs.py"), "test", "--", "true"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        for _ in range(100):
            if waits.jobs():
                break
            await asyncio.sleep(0.05)
        before = sorted(str(x) for x in (tmp_path / "jobs").rglob("*"))
        assert await told(hub, k) == []
        assert before == sorted(str(x) for x in (tmp_path / "jobs").rglob("*"))
        # half a day in the queue is no longer a reason to say nothing: the line says what it is
        late = await told(hub, k, timedelta(hours=13))
    finally:
        p.terminate()
        p.wait()
    assert len(late) == 1 and "waits for a test job, queued since" in late[0]
    assert "overdue" in late[0]


@pytest.mark.parametrize(
    "pid,since", [(2**22 + 12345, 0), (None, 13 * 3600)], ids=["dead process", "too old"]
)
async def test_a_ticket_left_behind_or_too_old_hides_nothing(hub, repo, tmp_path, pid, since):
    k = await card(hub, await setup(hub, repo), "Left lying", "in_progress")
    ticket(tmp_path, "queued", E1, pid, since)
    assert len(await told(hub, k)) == 1


async def test_somebody_elses_wait_is_no_excuse(hub, repo, tmp_path):
    k = await card(hub, await setup(hub, repo), "Left lying", "in_progress")
    await ask(hub, E2)
    await hold(hub, E2)
    ticket(tmp_path, "queued", E2)
    assert len(await told(hub, k)) == 1


@pytest.mark.parametrize("why", ["ask", "hold"])
async def test_an_overdue_wait_is_told_and_named(hub, repo, why):
    k = await card(hub, await setup(hub, repo), "Waits too long", "in_progress")
    await (ask(hub, minutes=60) if why == "ask" else hold(hub, hours=1))
    said = await told(hub, k)
    what = {"ask": "an answer from Ayman (ask_owner)", "hold": "its usage limit to reset"}[why]
    assert len(said) == 1 and f"It waits for {what}, and that is overdue." in said[0]


@pytest.mark.parametrize("why", ["ask", "hold", "hub paused", "child", "job"])
async def test_a_wait_that_ended_gives_the_holder_time_then_the_card_is_told_of_once(
    hub, repo, tmp_path, why
):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waited, then left", "in_progress")
    end = datetime.now(UTC) + timedelta(hours=8)
    iso = truth._iso(end)
    if why == "ask":
        await put(hub, "UPDATE owner_asks SET answered_at=?, answered_by='ayman', answer='pg' WHERE id=?", iso, await ask(hub))  # fmt: skip
    elif why == "hold":
        await hold(hub)
        await put(hub, "UPDATE quota_holds SET released_at=?", iso)
    elif why == "hub paused":
        await put(hub, "UPDATE hub_state SET value='0', updated_by='ayman', updated_at=? WHERE key='paused'", iso)  # fmt: skip
    elif why == "child":
        child = await card(hub, t, "part one", "in_progress")
        await put(hub, "UPDATE tasks SET parent_id=?, assignee_id=?, state='completed', updated_at=? WHERE message_id=?", k, E2, iso, child)  # fmt: skip
    else:
        (tmp_path / "jobs").mkdir()
        (tmp_path / "jobs/waits.jsonl").write_text(json.dumps({"who": E1, "ended": end.timestamp()}) + "\n")  # fmt: skip
    assert await told(hub, k, timedelta(hours=9)) == []
    assert len(await told(hub, k, timedelta(hours=11, minutes=1))) == 1
    assert len(await told(hub, k, timedelta(hours=12))) == 1  # once


async def test_a_busy_holder_who_waits_is_not_told_of_as_stale_either(hub, repo):
    """The other list: untouched for a day while its owner is active on other work."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits", "in_progress")
    later = datetime.now(UTC) + timedelta(hours=30)
    await put(hub, "INSERT INTO audit_log(at, agent_id, action) VALUES (?,?,'x')", truth._iso(later - timedelta(minutes=5)), E1)  # fmt: skip
    assert [x["id"] for x in await forgotten.scan_stale_active(hub.db, later)] == [k]
    assert [x["id"] for x in await truth.stale(hub.db, later)] == [k]
    await ask(hub)
    assert await forgotten.scan_stale_active(hub.db, later) == []
    assert await truth.stale(hub.db, later) == []


@pytest.mark.parametrize("why", ["", "ask", "hold", "queued", "team paused"])
async def test_a_review_waits_with_its_reviewer(hub, repo, tmp_path, why):
    t = await setup(hub, repo)
    k = await card(hub, t, "To review", "in_progress")
    assert (await move(t, "e1", k, "review", reviewer=E2)).status_code == 200
    if why == "ask":
        await ask(hub, E2)
    elif why == "hold":
        await hold(hub, E2, 48)
    elif why == "queued":
        ticket(tmp_path, "queued", E2, since=-24 * 3600)  # queued an hour before the sweep below
    elif why == "team paused":
        await pause_team(hub)
    assert len(await told(hub, k, timedelta(hours=25))) == (0 if why else 1)


async def test_a_job_the_reviewer_has_finished_does_not_put_off_a_review_a_day_old(hub, repo, tmp_path):  # fmt: skip
    """A busy reviewer ends a job every hour or two: the three hours after each would hold the reminder back all night."""
    t = await setup(hub, repo)
    k = await card(hub, t, "To review", "in_progress")
    assert (await move(t, "e1", k, "review", reviewer=E2)).status_code == 200
    (tmp_path / "jobs").mkdir()
    ended = datetime.now(UTC) + timedelta(hours=24, minutes=30)
    (tmp_path / "jobs/waits.jsonl").write_text(json.dumps({"who": E2, "ended": ended.timestamp()}) + "\n")  # fmt: skip
    assert len(await told(hub, k, timedelta(hours=25))) == 1


async def test_a_paused_team_gets_no_backlog_list(hub, repo):
    t = await setup(hub, repo)
    await card(hub, t, "Some day", "backlog")
    await pause_team(hub)
    await forgotten.sweep(hub.db, None, datetime.now(UTC) + NINE)
    assert await dms(hub, "backlog_list") == []
    await put(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    await forgotten.sweep(hub.db, None, datetime.now(UTC) + NINE)
    assert len(await dms(hub, "backlog_list")) == 1


async def test_a_card_blocked_on_somebody_is_still_not_forgotten(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Blocked", "in_progress")
    await block(t, k)
    assert await told(hub, k) == []


async def test_a_card_that_asked_and_names_nobody_is_told_of_after_a_day_in_one_line(hub, repo):
    """input_required without a blocker: shown in progress, and no check looked at it (some have stood so for a month)."""
    t = await setup(hub, repo)
    ks = [await card(hub, t, f"Which one {i}?", "in_progress") for i in range(3)]
    for k in ks:
        r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "input_required"})
        assert r.status_code == 200
    later = datetime.now(UTC) + timedelta(hours=25)
    await forgotten.sweep(hub.db, None, later)
    await forgotten.sweep(hub.db, None, later + timedelta(hours=1))
    said = [d["body"] for d in await dms(hub, "stale_active_cards")]
    assert len(said) == 1 and all(k in said[0] for k in ks) and "asked for input" in said[0]
    assert await dms(hub, "forgotten_card") == []


async def test_a_job_that_ended_is_still_found_after_a_day_of_others_waiting(tmp_path, monkeypatch):
    """agent-job writes a line a minute for each job that waits: they must not push the ends out of what is read."""
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path))
    end = datetime(2026, 12, 1, tzinfo=UTC)
    line = {"who": E2, "lane": "test", "queued": 1.8e9, "started": 1.8e9, "waiting": "waiting in line, 3 ahead"}  # fmt: skip
    (tmp_path / "waits.jsonl").write_text(
        json.dumps({"who": E1, "ended": end.timestamp()})
        + "\n"
        + (json.dumps(line) + "\n") * 1440 * 6
    )
    assert waits._job_ended(E1) == waits._iso(end)

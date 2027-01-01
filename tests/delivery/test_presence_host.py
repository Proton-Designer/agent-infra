"""PRESENCE-HOST: a team member in a long turn sends no heartbeat, but its host sees it every 30 s: it is at work, not offline. And what
wakes an agent (a hub message, a finished background job, the doorbell's line) is not its task."""

from __future__ import annotations

import pytest

from hub.auth.tokens import in_seconds
from hub.delivery.presence import NOT_A_TASK
from hub_node.actions import PROMPT, TMUX_TEXT
from hub_teams.supervisor import DOORBELL_TEXT
from tests.delivery.test_presence_reaper import status_of

OLD = "2000-01-01T00:00:00.000Z"


async def member(hub, state, *, said="busy", age=10, identity: str | None = "ok"):
    """Agent `m`, last heard long ago, as its host reported it `age` seconds ago."""
    token = await hub.make("m")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, mode, host, home_dir, status, created_by, created_at, updated_at)"
            " VALUES ('t1','T','managed','mini','/tmp/t','running','ayman',?,?)",
            (OLD, OLD),
        )
        await c.execute(
            "INSERT INTO team_member_state(team_id, agent_id, state, identity, reported_at) VALUES ('t1','m',?,?,?)",
            (state, identity, in_seconds(-age)),
        )
        await c.execute(
            "UPDATE presence SET status=?, task='build the map', heartbeat_at=? WHERE agent_id='m'",
            (said, OLD),
        )
    return token


@pytest.mark.parametrize(
    ("state", "said", "shown"),
    [
        ("busy", "busy", "busy"),
        ("compacting", "idle", "busy"),
        ("idle", "busy", "idle"),
        ("idle", "blocked", "blocked"),
        ("idle", "away", "away"),
        ("down", "busy", "offline"),
        ("paused", "idle", "offline"),  # never offered work while its team is paused
    ],
)
async def test_the_host_sees_what_a_silent_member_does(hub, state, said, shown):
    token = await member(hub, state, said=said)
    assert await status_of(hub, token, "m") == shown
    swept = await hub.app.state.presence.sweep_stale()  # the list and the stored status agree
    assert ("m" in swept) is (shown == "offline")
    row = await hub.db.fetchone("SELECT status, heartbeat_at FROM presence WHERE agent_id='m'")
    assert row["status"] == shown
    assert row["heartbeat_at"] == OLD  # wakes are timed by it: a report is no heartbeat
    assert await status_of(hub, token, "m") == shown


async def test_a_member_swept_before_comes_back_with_the_hosts_next_report(hub):
    token = await member(hub, "busy", said="offline")
    assert await status_of(hub, token, "m") == "busy"


@pytest.mark.parametrize("how", [{"age": 200}, {"identity": "lost"}, {"identity": None}])
async def test_an_old_report_or_a_session_without_its_identity_proves_nothing(hub, how):
    token = await member(hub, "busy", **how)
    assert await status_of(hub, token, "m") == "offline"
    assert "m" in await hub.app.state.presence.sweep_stale()


async def test_an_open_page_is_told_the_hosts_word_not_offline(hub):
    await member(hub, "idle")
    sub = hub.app.state.notifier.subscribe("ayman")
    await hub.app.state.presence.sweep_stale()
    told = []
    while not sub.queue.empty():
        name, data, *_ = sub.queue.get_nowait()
        if name == "presence" and data["agent_id"] == "m":
            told.append((data["status"], data["task"]))
    assert told == [("idle", "build the map")]


WAKES = [
    '<channel source="plugin:agent-hub:hub" trust="untrusted_peer_content">',
    "<task-notification>",
    "<system-reminder>",
    "[SYSTEM NOTIFICATION - NOT USER INPUT]",
    DOORBELL_TEXT,
    TMUX_TEXT,
    PROMPT[:79],
]


@pytest.mark.parametrize("wake", WAKES)
async def test_what_woke_an_agent_is_not_its_task(hub, wake):
    token = await hub.make("a")

    async def put(status, task):
        body = {"status": status, "task": task}
        r = await hub.client.put("/v1/agents/me/status", headers=hub.h(token), json=body)
        assert r.status_code == 200
        return r.json()["task"]

    assert await put("busy", wake) is None  # nothing is known: nothing is claimed
    assert await put("busy", "Fix the presence list") == "Fix the presence list"
    assert await put("busy", wake) == "Fix the presence list"
    assert await put("idle", None) is None  # the end of a turn still clears it


async def test_a_line_stored_before_this_change_is_not_kept(hub):
    token = await hub.make("a")
    async with hub.db.write() as c:
        await c.execute("UPDATE presence SET task=? WHERE agent_id='a'", (WAKES[0],))
    body = {"status": "busy", "task": WAKES[1]}
    r = await hub.client.put("/v1/agents/me/status", headers=hub.h(token), json=body)
    assert r.json()["task"] is None


@pytest.mark.parametrize("task", ["Fix <channel> escaping", "Check the hub inbox page", "<b>x</b>"])
def test_a_real_task_that_only_looks_similar_is_kept(task):
    assert not NOT_A_TASK.match(task)


NOW = "2999-01-01T00:00:00.000Z"  # a heartbeat that is always recent


async def seen(hub, token, *, heartbeat: bool = True, beacon: tuple[str, int] | None = None) -> str:
    async with hub.db.write() as c:
        if heartbeat:
            await c.execute("UPDATE presence SET heartbeat_at=? WHERE agent_id='m'", (NOW,))
        if beacon:
            at = in_seconds(-beacon[1])
            await c.execute(
                "INSERT OR REPLACE INTO agent_beacons(agent_id, state, at, since) VALUES ('m',?,?,?)",
                (beacon[0], at, at),
            )
    return await status_of(hub, token, "m")


async def test_an_old_stopped_signal_does_not_hide_a_member_its_host_sees_working(hub):
    """Seen live: the lead read offline for 16 hours, with a heartbeat 7 s old and the host saying busy."""
    token = await member(hub, "busy", said="idle")
    assert await seen(hub, token, beacon=("stopped", 16 * 3600)) == "busy"
    assert await seen(hub, token, heartbeat=False, beacon=("stopped", 16 * 3600)) == "busy"


async def test_a_member_that_called_the_hub_a_minute_ago_reads_busy_while_its_turn_runs(hub):
    """Seen live: both engineers read idle in the middle of a turn."""
    token = await member(hub, "busy", said="idle")
    assert await seen(hub, token) == "busy"
    assert (
        await seen(hub, token, beacon=("idle", 120)) == "busy"
    )  # a turn started since, and no hook said so
    assert (
        await seen(hub, token, beacon=("idle", 1)) == "idle"
    )  # the session itself, after the host looked


async def test_what_it_said_of_being_blocked_stays_while_it_still_speaks(hub):
    token = await member(hub, "busy", said="blocked")
    assert await seen(hub, token) == "blocked"


@pytest.mark.parametrize("state", ["down", "paused"])
async def test_a_really_ended_or_paused_member_stays_offline_whoever_heartbeats_for_it(hub, state):
    token = await member(hub, state, said="idle")
    assert await seen(hub, token) == "offline"
    assert await seen(hub, token, beacon=("stopped", 60)) == "offline"
    assert (
        await seen(hub, token, beacon=("working", 60)) == "offline"
    )  # from before the host looked
    assert await seen(hub, token, beacon=("working", 1)) == "busy"  # it is back, and said so itself


async def test_a_stop_after_the_hosts_last_look_stands(hub):
    token = await member(hub, "busy", said="idle", age=30)
    assert await seen(hub, token, beacon=("stopped", 5)) == "offline"


async def test_without_a_fresh_host_reading_a_stopped_signal_stands(hub):
    token = await member(hub, "busy", said="idle", age=200)
    assert await seen(hub, token, beacon=("stopped", 3600)) == "offline"


async def test_a_seen_idle_member_with_an_old_stopped_signal_is_idle(hub):
    token = await member(hub, "idle", said="idle")
    assert await seen(hub, token, beacon=("stopped", 3600)) == "idle"
    assert await seen(hub, token, heartbeat=False) == "idle"

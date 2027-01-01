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

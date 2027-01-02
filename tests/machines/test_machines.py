"""TASK-203: who may report a machine's health, what is stored, and online/offline."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import service as agents
from hub.machines import service

pytestmark = pytest.mark.asyncio

GIB = 1024**3
METRICS = {
    "chip": "Apple M6", "cores": 12, "mem_total": 16 * GIB, "os": "macOS 27.2.1", "uptime_s": 16000, "pressure": 1, "free_pct": 80,
    "cpu_pct": 5, "load": [2.1, 1.9, 1.8], "memory": {"apps": 5 * GIB, "wired": 2 * GIB, "compressed": GIB, "cache": 5 * GIB, "free": 2 * GIB},
    "swap": {"total": 3 * GIB, "used": GIB}, "disk": {"free": 118 * 10**9, "total": 228 * 10**9}, "power": "AC power",
    "top": [{"name": "whisper-server", "bytes": 700_000_000}],
}  # fmt: skip


async def make(hub, agent_id, scopes, machine=None, kind="claude_code", tier="local"):
    made = await agents.create_permanent(
        hub.db, "test", id=agent_id, kind=kind, tier=tier, scopes=scopes, machine=machine
    )
    return hub.h(made.token)


async def put(hub, headers, host="mini", metrics=METRICS):
    return await hub.client.put(
        f"/v1/machines/{host}/metrics", headers=headers, json={"metrics": metrics}
    )


async def test_only_that_hosts_supervisor_or_the_owner_may_report(hub):
    sup = await make(
        hub, "team-provisioner", ["hub:read", "hub:teams", "hub:provision"], machine="mini"
    )
    plain = await make(hub, "plain", ["hub:read", "hub:send"], machine="mini")
    director = await make(
        hub, "director", ["hub:read", "hub:teams", "hub:directives"], machine="mini"
    )
    nomachine = await make(hub, "prov-nowhere", ["hub:read", "hub:provision"], machine=None)
    assert (await put(hub, sup)).status_code == 200
    r = await put(hub, sup, host="macbook")
    assert r.status_code == 403, "a supervisor must not report another host"
    for who in (plain, director, nomachine):
        assert (await put(hub, who)).status_code == 403
        assert (await put(hub, who, host="macbook")).status_code == 403
    assert (
        await hub.client.put("/v1/machines/mini/metrics", json={"metrics": METRICS})
    ).status_code == 401
    assert (await put(hub, hub.h(hub.admin), host="macbook")).status_code == 200  # owner/admin
    assert (await put(hub, hub.h(hub.admin), host="Not A Host!")).status_code in (404, 422)
    hosts = [r["host"] for r in await hub.db.fetchall("SELECT host FROM machines ORDER BY host")]
    assert hosts == ["macbook", "mini"]
    # reading is the owner's / admin's: not even the supervisor lists machines
    assert (await hub.client.get("/v1/machines", headers=sup)).status_code == 403
    assert (await hub.client.get("/v1/machines", headers=plain)).status_code == 403
    assert (await hub.client.get("/v1/machines", headers=hub.h(hub.admin))).status_code == 200


async def test_a_report_is_rebuilt_from_known_keys_only(hub):
    h = hub.h(hub.admin)
    evil = {**METRICS, "secret": "ahk_nope", "chip": "x" * 500, "pressure": 3, "cpu_pct": 900, "cores": True,
            "top": [{"name": "/Users/x/private --token abc", "bytes": 5}, {"name": "ok", "bytes": 5, "args": "--token"}, {"name": "b", "bytes": -1}, {"name": "c", "bytes": 1}],
            "memory": {"apps": 1, "extra": "y"}, "load": ["a", 1.234, float(10**9)]}  # fmt: skip
    assert (await put(hub, h, metrics=evil)).status_code == 200
    row = await hub.db.fetchone("SELECT metrics FROM machines WHERE host='mini'")
    got = service.cm.loads(row["metrics"], {})
    assert (
        "secret" not in got
        and "ahk_" not in row["metrics"]
        and "token" not in row["metrics"]
        and "/Users" not in row["metrics"]
    )
    assert (
        len(got["chip"]) == 60
        and "pressure" not in got
        and "cpu_pct" not in got
        and "cores" not in got
    )
    assert (
        got["top"] == [{"name": "ok", "bytes": 5}]
        and got["memory"] == {"apps": 1}
        and got["load"] == [1.23]
    )
    assert (await put(hub, h, metrics="not an object")).status_code == 422
    assert (await put(hub, h, metrics={"pad": "z" * 100_000})).status_code == 413
    assert (
        len((await hub.db.fetchone("SELECT metrics FROM machines WHERE host='mini'"))["metrics"])
        <= service.MAX_METRICS
    )


async def test_online_offline_and_not_connected(hub):
    assert (await put(hub, hub.h(hub.admin))).status_code == 200
    now = datetime.now(UTC)
    by = {m["host"]: m for m in await service.list_machines(hub.db, now)}
    assert (
        by["mini"]["state"] == "online"
        and by["macbook"]["state"] == "not_connected"
        and by["macbook"]["metrics"] == {}
    )
    assert {
        m["state"]
        for m in await service.list_machines(hub.db, now + timedelta(seconds=110))
        if m["host"] == "mini"
    } == {"online"}
    later = {
        m["host"]: m for m in await service.list_machines(hub.db, now + timedelta(seconds=130))
    }
    assert later["mini"]["state"] == "offline" and later["mini"]["metrics"]["chip"] == "Apple M6"


async def test_agents_count_is_live_claude_sessions_on_that_machine(hub):
    await make(hub, "cc-a", ["hub:read"], machine="mini")
    await make(hub, "cc-b", ["hub:read"], machine="mini")
    await make(hub, "cc-idle", ["hub:read"], machine="mini")
    await make(hub, "cc-mb", ["hub:read"], machine="macbook")
    ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    async with hub.db.write() as c:
        for a, status, beat in (
            ("cc-a", "idle", ts),
            ("cc-b", "busy", ts),
            ("cc-idle", "idle", "2020-01-01T00:00:00.000Z"),
            ("cc-mb", "offline", ts),
        ):
            await c.execute(
                "INSERT INTO presence(agent_id, status, heartbeat_at, connected) VALUES (?,?,?,0) ON CONFLICT(agent_id) DO UPDATE SET status=excluded.status, heartbeat_at=excluded.heartbeat_at, connected=0",
                (a, status, beat),
            )
    by = {m["host"]: m for m in await service.list_machines(hub.db)}
    assert by["mini"]["sessions"] == 2 and by["macbook"]["sessions"] == 0


async def test_the_body_is_capped_and_bad_text_cannot_break_the_page(hub):
    raw = {**hub.h(hub.admin), "content-type": "application/json"}
    url = "/v1/machines/mini/metrics"

    async def chunks():  # no Content-Length: counted as it arrives
        yield b'{"metrics":{"pad":"'
        for _ in range(40):
            yield b"z" * 1024
        yield b'"}}'

    assert (await hub.client.put(url, headers=raw, content=chunks())).status_code == 413
    for bad in (b"not json", b"[" * 9000, b"\xff\xfe{"):
        assert (await hub.client.put(url, headers=raw, content=bad)).status_code == 422
    assert (
        await hub.client.put(url, content=b"z" * 100_000)
    ).status_code == 401  # auth comes first
    body = b'{"metrics":{"chip":"a\\ud800b","os":"x\\udfff","top":[{"name":"p\\ud800","bytes":1}]}}'
    assert (await hub.client.put(url, headers=raw, content=body)).status_code == 200
    got = (await hub.client.get("/v1/machines", headers=hub.h(hub.admin))).json()["machines"][0][
        "metrics"
    ]
    assert got["chip"] == "a?b" and got["os"] == "x?" and got["top"] == [{"name": "p?", "bytes": 1}]


async def test_an_overload_alert_is_stored_shown_and_told_to_the_owner_once(hub):
    """RUNAWAY-GUARD C: the supervisor's alert reaches the machine row and Ayman's system DM (pushed), not once per 30 s report
    and not once an hour: while it lasts it is a line in the daily digest."""
    sup = await make(
        hub, "team-provisioner", ["hub:read", "hub:teams", "hub:provision"], machine="mini"
    )
    alert = "Load 147 on 12 cores for 5+ min. Busiest: zsh (ulm/ulm-engineer-1) 100%."
    body = {
        **METRICS,
        "alert": alert,
        "hogs": [
            {"owner": "ulm/ulm-engineer-1", "name": "zsh", "pct": 100},
            {"owner": "<b>", "name": "x" * 200, "pct": -5},
        ],
    }
    for _ in range(3):
        assert (await put(hub, sup, metrics=body)).status_code == 200
    told = await hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE '%overloaded%'"
    )
    assert (
        len(told) == 1
        and "mini is overloaded" in told[0]["body"]
        and "ulm-engineer-1" in told[0]["body"]
    )
    row = [m for m in await service.list_machines(hub.db) if m["host"] == "mini"][0]
    assert (
        row["metrics"]["alert"] == alert
        and row["metrics"]["hogs"][0]["pct"] == 100
        and len(row["metrics"]["hogs"]) == 1
    )
    # hours later it still goes on: not said again
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE machines SET metrics=json_set(metrics, '$.alert_told', '2020-01-01T00:00:00.000Z') WHERE host='mini'"
        )
    assert (await put(hub, sup, metrics=body)).status_code == 200
    told = await hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE '%overloaded%'"
    )
    assert len(told) == 1
    # a clean report clears it; the next overload is told at once when he heard of none in the last six hours, and not before
    assert (await put(hub, sup)).status_code == 200
    assert (
        "alert"
        not in [m for m in await service.list_machines(hub.db) if m["host"] == "mini"][0]["metrics"]
    )
    for ago, lines in ((0, 1), (7 * 3600, 2)):
        assert (await put(hub, sup)).status_code == 200
        async with hub.db.write() as c:
            await c.execute(
                "UPDATE hub_state SET value=json_set(value,'$.at',json_extract(value,'$.at')-?) WHERE key='told:overload:mini'",
                (ago,),
            )
        assert (await put(hub, sup, metrics=body)).status_code == 200
        told = await hub.db.fetchall(
            "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE '%overloaded%'"
        )
        assert len(told) == lines

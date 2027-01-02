"""RM-1b: the resource panel on the Agents page, from the picture in a machine's health report."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub_teams.resources import judge, readings
from tests.console.test_console import fake_probe, login
from tests.machines.test_machines import GIB, METRICS, make

pytestmark = pytest.mark.asyncio


def stamp(ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(seconds=ago)).isoformat().replace("+00:00", "Z")


def picture(ago: int = 0, **extra) -> dict:
    return {
        "v": 1,
        "at": stamp(ago),
        "mode": "practice",
        "level": {"name": "tight", "since": stamp(600), "why": "13 GB of disk is free (under 15)"},
        "resources": [
            {"key": "memory", "used_pct": 62, "free": 6 * GIB, "unit": "bytes", "text": "6 GB free for work"},
            {"key": "disk", "used_pct": 94, "free": 13 * GIB, "unit": "bytes", "text": "",
             "forecast": {"out_in_s": 1500, "text": "falling"}},
            {"key": "gpu", "used_pct": None, "text": "not known"},
        ],
        "owners": [{"owner": "<img src=x>", "kind": "agent", "bytes": GIB, "idle_s": 7200}]
        + [{"owner": f"o{i}", "kind": "app", "bytes": 1024**2 * (i + 1)} for i in range(11)]
        + [{"owner": "others", "kind": "other", "bytes": 5 * GIB}, {"owner": "unknown", "kind": "unknown", "bytes": 1}],
        "leftovers": [
            {"what": "test browser", "owner": "unknown", "bytes": GIB, "age_s": 200000, "would": "list", "why": "no owner"},
        ]
        + [{"what": "old server", "owner": "o1", "bytes": GIB, "age_s": 4000, "would": "close", "why": "idle"}] * 3,
        "did": [{"at": stamp(), "what": "close a test browser", "freed": GIB, "practice": True},
                {"at": stamp(3 * 86400), "what": "three days ago", "freed": 0, "practice": True}],
        "self": {"bytes": 31 * 1024**2, "cpu_pct": 0.4},
        "cmdline": "python secret",
        **extra,
    }  # fmt: skip


async def put(hub, resources=None, host="mini"):
    metrics = {**METRICS, **({"resources": resources} if resources is not None else {})}
    r = await hub.client.put(
        f"/v1/machines/{host}/metrics", headers=hub.h(hub.admin), json={"metrics": metrics}
    )
    assert r.status_code == 200, r.text


async def panel(c) -> str:
    return (await c.get("/dashboard/fragments/resources")).text


async def test_nothing_reported_is_not_known_and_never_calm(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    h = await panel(c)
    assert "Mac mini: not known" in h and "has not reported yet" in h
    assert "calm" not in h and "MacBook" not in h
    page = (await c.get("/dashboard/agents")).text
    assert 'id="resources"' in page and "Mac mini: not known" in page and "resources.css" in page
    await put(hub)  # a health report without a picture changes nothing
    assert "has not reported yet" in await panel(c)


async def test_a_full_picture(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await put(hub, picture())
    h = await panel(c)
    assert "Mac mini: tight" in h and "under 15" in h and "practice mode" in h
    assert "6 GB free for work" in h and "13 GB free" in h and "runs out in about 25 min" in h
    assert h.count("<li") >= 10 and "Claude plan" in h and "not known" in h
    assert h.count('class="rm-bar"') == 2, "no bar for a reading that failed"
    assert (
        "idle 2 h" in h
        and "everything else" in h
        and "others" not in h
        and "<span>unknown</span>" in h
    )
    assert "would close" in h and "listed only" in h and "2 days old" in h
    assert "old server × 3" in h and h.count("old server") == 1 and "3 GB" in h
    assert "close a test browser" in h and "1 GB would be freed" in h and "three days ago" not in h
    assert "31 MB of memory and 0.4% of one core" in h
    assert "<img" not in h and "style=" not in h and "secret" not in h
    assert h.count("<button") == 1, "Pause (RM-7) is the only one: no other step has a button yet"
    stored = (await c.get("/v1/machines", headers=hub.h(hub.admin))).text
    assert "secret" not in stored


async def test_an_old_picture_says_since_when_and_shows_no_numbers(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await put(hub, picture(ago=600, level={"name": "calm"}))
    h = await panel(c)
    assert "Mac mini: not known since" in h and "calm" not in h and "rm-bar" not in h
    await put(hub)  # the next report carries no picture: the old one is kept with its own time
    assert "Mac mini: not known since" in await panel(c)


async def test_calm_needs_memory_and_disk(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await put(hub, picture(level={"name": "calm", "why": "plenty of room"}, resources=[]))
    h = await panel(c)
    assert "Mac mini: not known" in h and "Memory and Disk could not be read" in h
    assert "Mac mini: calm" not in h


async def test_long_lists_are_cut_and_never_refuse_the_report(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    long = "x" * 200  # longer than any cap; the whole report stays under the 16 KB the hub takes
    await put(
        hub,
        picture(
            owners=[{"owner": long[:60] + str(i), "bytes": 1} for i in range(45)],
            leftovers=[{"what": long[:100], "why": long} for _ in range(15)],
            did=[{"at": stamp(), "what": f"step {i}"} for i in range(20)],
        ),
    )
    r = await c.get("/v1/machines", headers=hub.h(hub.admin))
    got = next(m for m in r.json()["machines"] if m["host"] == "mini")["metrics"]
    res = got["resources"]
    assert (len(res["owners"]), len(res["leftovers"]), len(res["did"])) == (40, 12, 8)
    assert len(res["leftovers"][0]["why"]) == 160 and res["did"][-1]["what"] == "step 19"
    assert got["cores"] == 12
    for junk in ("text", [1], {"at": 5}, {"at": stamp(), "resources": "x", "level": [1]}):
        await put(hub, junk)
    assert "Mac mini: not known" in await panel(c)


async def test_pause_is_one_button_for_the_owner_and_shows_since_when_and_by_whom(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    h = await panel(c)
    assert ">Pause</button>" in h, "there before any picture: it must always be reachable"
    url = "/dashboard/resources/mini/pause"
    assert (await c.post(url, data={"paused": "1"})).status_code == 403, (
        "not sent by the page itself"
    )
    htmx = {"HX-Request": "true"}
    assert (await c.post(url, data={"paused": "yes"}, headers=htmx)).status_code == 422
    assert (
        await c.post("/dashboard/resources/Bad_Host/pause", data={"paused": "1"}, headers=htmx)
    ).status_code == 422
    r = await c.post(url, data={"paused": "1"}, headers=htmx)
    assert r.status_code == 200 and "Asked to pause" in r.text and ">Resume</button>" in r.text, (
        r.text
    )

    got = await hub.client.get("/v1/machines/mini/pause", headers=hub.h(hub.admin))
    order = got.json()["order"]
    assert order["paused"] is True and order["at"]
    stranger = await make(hub, "stranger", ["hub:read"])
    assert (await hub.client.get("/v1/machines/mini/pause", headers=stranger)).status_code == 403

    held = {"paused": True, "at": order["at"], "by": "Ayman, on the console"}
    await put(hub, picture(pause=held, on=["trim"]))
    h = await panel(c)
    assert "Paused since" in h and "by Ayman, on the console" in h and "Asked to" not in h
    assert ">Resume</button>" in h and "Acting by itself" not in h

    r = await c.post(url, data={"paused": "0"}, headers=htmx)
    assert "Asked to resume" in r.text and ">Pause</button>" in r.text
    await put(hub, picture(pause={"paused": False, "at": stamp(), "by": "lead"}, on=["trim"]))
    h = await panel(c)
    assert "Paused since" not in h and "Acting by itself: trim." in h and "Asked to" not in h


def docker_row(machine: tuple[int, int] | None) -> dict:
    got = judge.resources(
        readings.Reading(at=0.0), None, {}, {"text": "steady"}, {"text": "steady"}, machine
    )
    return next(x for x in got if x["key"] == "docker")


@pytest.mark.asyncio
async def test_the_docker_machine_shows_under_its_own_name(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await put(hub, picture(resources=[docker_row((400 * 1024**2, 2 * GIB))]))
    h = await panel(c)
    assert "Docker memory" in h and "0.4 GB free of 2.0 GB" in h
    assert (
        "too little for a new database" in h and "would be tight" not in h
    )  # the level counts it now
    await put(hub, picture(resources=[docker_row(None)]))
    h = await panel(c)
    assert "Docker memory" in h and "free of" not in h

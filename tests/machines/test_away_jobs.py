"""AWAY, the hub's half: a letter box between two supervisors. It keeps nothing, and a machine that is gone holds nobody."""

from __future__ import annotations

import pytest

from hub.agents import service as agents
from hub.machines.away import OFFER_S, TAKER_S, AwayJobs

ID, ID2 = "a" * 32, "b" * 32
DONE = {"id": ID, "rc": 0, "ran_s": 4.2, "tail": "3 passed", "why": ""}


def offer(ident: str = ID, **more) -> dict:
    return {"id": ident, "machine": "workbench", "repo": "someone/thing", "commit": "c" * 40,
            "args": ["tests/test_a.py"], "at": 1.0, **more}  # fmt: skip


@pytest.fixture
def box():
    now = [1000.0]
    b = AwayJobs(lambda: now[0])
    b.now = now  # type: ignore[attr-defined]
    return b


def test_an_offer_is_taken_once_and_its_result_comes_back(box):
    assert box.offer("mini", [offer()]) == {ID: {"state": "offered"}}
    job = box.take("workbench", None, None, True)["job"]
    assert job == {"id": ID, "repo": "someone/thing", "commit": "c" * 40, "args": ["tests/test_a.py"]}  # fmt: skip
    assert box.take("workbench", ID, None, False) == {"stop": False}
    assert box.offer("mini", [offer()])[ID]["state"] == "running"
    assert box.take("workbench", None, DONE, True) == {}
    got = box.offer("mini", [offer()])[ID]
    assert (got["state"], got["rc"], got["tail"]) == ("done", 0, "3 passed")


def test_only_the_machine_that_was_asked_gets_it_and_only_when_it_has_room(box):
    box.offer("mini", [offer()])
    assert box.take("other", None, None, True) == {}
    assert box.take("workbench", None, None, False) == {}
    assert "job" in box.take("workbench", None, None, True)
    assert box.take("other", None, DONE, False) == {}
    assert box.offer("mini", [offer()])[ID]["state"] == "running"


def test_an_offer_that_is_taken_back_stops_the_run(box):
    box.offer("mini", [offer()])
    box.take("workbench", None, None, True)
    assert box.offer("mini", []) == {}
    assert box.take("workbench", ID, None, False) == {"stop": True}


def test_a_waiting_machine_that_dies_takes_its_offers_along(box):
    box.offer("mini", [offer()])
    box.now[0] += OFFER_S + 1
    assert box.take("workbench", None, None, True) == {}


def test_a_machine_that_falls_silent_is_lost_and_does_not_get_the_job_again(box):
    box.offer("mini", [offer()])
    box.take("workbench", None, None, True)
    for _ in range(4):
        box.now[0] += TAKER_S / 3
        state = box.offer("mini", [offer()])[ID]["state"]
    assert state == "lost"
    assert box.take("workbench", None, None, True) == {}


def test_one_that_was_only_asleep_for_a_moment_still_brings_its_result(box):
    box.offer("mini", [offer()])
    box.take("workbench", None, None, True)
    for _ in range(4):
        box.now[0] += TAKER_S / 3
        box.offer("mini", [offer()])
    box.take("workbench", None, DONE, True)
    assert box.offer("mini", [offer()])[ID]["rc"] == 0


def test_a_restart_of_the_hub_does_not_stop_or_repeat_what_runs():
    box = AwayJobs()  # it knows nothing; the waiting machine says its offer again
    box.offer("mini", [offer()])
    assert box.take("workbench", ID, None, False) == {"stop": False}
    assert box.take("workbench", None, DONE, True) == {}
    assert box.offer("mini", [offer()])[ID]["rc"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "../x"}, {"machine": "mini"}, {"machine": "A B"}, {"repo": "https://u:p@x/y/z"}, {"commit": "main"},
        {"args": []}, {"args": "tests"}, {"args": [1]}, {"args": ["x" * 301]}, {"args": ["x"] * 61},
    ],
)  # fmt: skip
def test_what_is_not_an_offer_is_not_kept(box, bad):
    assert box.offer("mini", [offer(**bad)]) == {}


@pytest.mark.parametrize("rc", [None, "0", False, 0.0])
def test_only_a_real_zero_is_green(box, rc):
    box.offer("mini", [offer()])
    box.take("workbench", None, None, True)
    box.take("workbench", None, {**DONE, "rc": rc}, True)
    assert box.offer("mini", [offer()])[ID]["rc"] == -1


@pytest.mark.asyncio
async def test_over_http_each_supervisor_speaks_for_its_own_machine(hub):
    scopes = ["hub:read", "hub:teams", "hub:provision"]
    h = {}
    for m in ("mini", "workbench"):
        made = await agents.create_permanent(
            hub.db, "test", id=f"team-provisioner-{m}", kind="claude_code", tier="local", scopes=scopes, machine=m
        )  # fmt: skip
        h[m] = hub.h(made.token)

    async def post(who: str, machine: str, body):
        return await hub.client.post(f"/v1/machines/{machine}/away-jobs", headers=h[who], json=body)

    assert (await post("mini", "mini", {"offers": [offer()]})).json() == {"offers": {ID: {"state": "offered"}}}  # fmt: skip
    assert (await post("mini", "workbench", {"taker": {"ready": True}})).status_code == 403
    got = (await post("workbench", "workbench", {"offers": [], "taker": {"ready": True}})).json()
    assert got["job"]["id"] == ID
    member = await hub.make("just-a-member")
    r = await hub.client.post("/v1/machines/mini/away-jobs", headers=hub.h(member), json={})
    assert r.status_code == 403
    assert (await post("mini", "mini", [1])).status_code == 422

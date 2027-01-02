# ruff: noqa: F811
"""HOME-STREAM: the lanes say only recorded steps, in plain words; what waits for him comes first; news is only to read."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from hub.console import stream_view
from hub.db.util import new_id, now
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.digest.test_digest import dm


def test_the_headline_says_how_many():
    assert stream_view.headline(0) == "Everything flows."
    assert stream_view.headline(1) == "One thing stands still until you answer."
    assert stream_view.headline(40) == "40 things stand still until you answer."


def test_a_step_is_said_in_plain_words_and_nothing_else_is():
    assert (
        stream_view.said("task.stage", {"from": "submitted", "to": "working"}, "Paint")
        == "Started “Paint”"
    )
    assert (
        stream_view.said("task.stage", {"from": "review", "to": "working"}, "Paint")
        == "“Paint” sent back for changes"
    )
    assert (
        stream_view.said("task.stage", {"from": "working", "to": "review"}, "Paint")
        == "“Paint” sent for review"
    )
    assert (
        stream_view.said("task.review.verdict", {"verdict": "APPROVE"}, "Paint")
        == "“Paint” approved"
    )
    assert stream_view.said("task.stage", {"to": "review", "ok": False}, "Paint") == ""
    assert stream_view.said("task.note", {}, "Paint") == ""


async def project(hub, pid: str, name: str) -> SimpleNamespace:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, created_at, updated_at) VALUES (?,?,?,?)",
            (pid, name, now(), now()),
        )
    return SimpleNamespace(id=pid, name=name)


async def step(
    hub, pid: str, title: str, minutes: int, detail: dict, state: str = "working"
) -> None:
    task, _ = await add_message(
        hub, "ayman", room=await dm(hub, "w1", "ayman"), body="b", kind="task", task=True
    )
    at = (
        (datetime.now(UTC) - timedelta(minutes=minutes))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET title=?, goal_id=?, state=? WHERE message_id=?",
            (title, pid, state, task),
        )
        await c.execute(
            "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,'w1','task.stage',?,?)",
            (new_id(), at, task, json.dumps(detail)),
        )


async def test_lanes_put_what_waits_first_then_what_moved_last(hub):
    await hub.make("w1")
    shop, shed, idle = [
        await project(hub, f"p{i}", n) for i, n in enumerate(("Shop", "Shed", "Idle"))
    ]
    await step(hub, shop.id, "Labels", 30, {"from": "submitted", "to": "working"})
    await step(hub, shed.id, "Roof", 5, {"from": "working", "to": "review"}, state="review")
    await step(
        hub, shed.id, "Too old", 60 * 11, {"from": "submitted", "to": "working"}, state="completed"
    )
    asks = [{"key": "tap:1", "id": "tap-1", "title": "Which roof?", "row": None, "project": idle}]
    got = await stream_view.build(hub.db, "ayman", asks, [shop, shed, idle], datetime.now(UTC))
    assert [x["name"] for x in got["lanes"]] == ["Idle", "Shed", "Shop"]
    assert [x["status"] for x in got["lanes"]] == ["waits for you", "resting", "1 at work"]
    assert [e["text"] for e in got["lanes"][1]["events"]] == ["“Roof” sent for review"]
    assert got["lanes"][2]["events"][0]["t"] in (-30, -31) and got["count"] == 1
    assert got["headline"] == "One thing stands still until you answer."


async def test_a_message_that_asks_nothing_is_not_a_question(hub):
    await hub.make("teller")
    await add_message(hub, "teller", room=await dm(hub, "teller", "ayman"), body="The shelf is up.")
    rows = [
        {
            "key": "agent:teller",
            "title": "x",
            "project": None,
            "row": {"key": "agent:teller", "type": "agent", "title": "x"},
        }
    ]
    got = await stream_view.build(hub.db, "ayman", rows, [], datetime.now(UTC))
    assert (
        got["count"] == 0 and got["to_read"] == 1 and got["lanes"] == [] and len(got["read"]) == 1
    )


def test_a_long_message_is_asked_in_its_asking_sentence():
    from hub.console import answerable

    report = (
        "The shelves are up and every box is labelled. " * 4 + "Should the old ones go to the shed?"
    )
    assert answerable.question_of(report) == "Should the old ones go to the shed?"
    assert answerable.question_of("Tea? Coffee is gone.") == "Tea? Coffee is gone."


def test_the_phones_day_gives_one_row_for_steps_of_a_card_in_a_row():
    steps = [
        {"t": -50, "text": "“Lamp” started", "card": "a"},
        {"t": -40, "text": "“Lamp” sent for review", "card": "a"},
        {"t": -30, "text": "“Shelf” approved", "card": "b"},
        {"t": -20, "text": "“Shelf” approved", "card": "c"},
        {"t": -10, "text": "“Lamp” approved", "card": "a"},
    ]
    lane = {"id": "p", "name": "Shed", "events": steps, "gates": [], "working": 1, "start": -50}
    got = stream_view.phone({"stream": {"lanes": [lane], "ask": [], "count": 0}})
    assert [e["text"] for e in got["events"]] == [
        "“Lamp” approved",
        "“Shelf” approved",
        "“Lamp” sent for review",
    ]

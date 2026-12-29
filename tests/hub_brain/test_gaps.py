# ruff: noqa: F811
"""Live projects on the hub against the notes of the Brain (hub/brain/gaps.py). The notes are a fake: three fields each."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.brain import gaps
from hub.brain.gaps import GraphNotes, Note, NotesUnknown
from hub.console.brain import BrainFetchError
from hub.delivery import digest
from hub.facts import service as facts
from tests.auth.conftest import Hub
from tests.delivery.conftest import hub  # noqa: F401

NOW = datetime(2027, 2, 10, 15, 0, tzinfo=UTC)
TZ = ZoneInfo("America/Chicago")


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


class Fake:
    def __init__(self, *notes: Note, why: str | None = None) -> None:
        self.notes, self.why, self.asked = list(notes), why, 0

    async def all(self) -> list[Note]:
        self.asked += 1
        if self.why:
            raise NotesUnknown(self.why)
        return self.notes


async def team(h: Hub, id: str, name: str, days: float, status: str = "running") -> None:
    async with h.db.write() as c:
        at = facts.iso(ago(days))
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,'mini',?,?,?)",
            (id, name, status, at, at),
        )


async def goal(h: Hub, title: str, days: float, refs=(), status: str = "active") -> None:
    async with h.db.write() as c:
        at = facts.iso(ago(days))
        await c.execute(
            "INSERT INTO goals(id, title, status, brain_refs, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (title, title, status, json.dumps(list(refs)), at, at),
        )


async def venture(h: Hub, name: str, status: str, days: float, *also: str) -> None:
    async with h.db.write() as c:
        at = facts.iso(ago(days))
        await c.execute(
            "INSERT INTO fact_subjects(id, name, kind, created_at, created_by) VALUES (?,?,'venture',?,'ayman')",
            (name, name, at),
        )
        for label in (name, *also):
            await c.execute(
                "INSERT INTO fact_aliases(norm, label, subject_id, created_at) VALUES (?,?,?,?)",
                (gaps.key(label), label, name, at),
            )
        await c.execute(
            "INSERT INTO facts(id, subject_id, attribute, value, category, kind, source, state, said_by, said_at, created_at)"
            " VALUES (?,?,'status',?,'venture','declared','owner','current','ayman',?,?)",
            (name, name, status, at, at),
        )


async def written(h: Hub) -> int:
    row = await h.db.fetchone("SELECT total_changes() AS n")
    assert row is not None
    return row["n"]


async def test_what_has_no_note_and_what_has_an_old_one(hub: Hub):
    await team(hub, "flow", "FlowMetric", 1)
    await team(hub, "agent-hub", "Agent Hub", 1)
    await team(hub, "fresh", "Fresh Thing", 2)
    await team(hub, "gone", "Gone", 1, status="archived")
    await goal(hub, "Win the pitch", 1, refs=["drive-1"])
    await goal(hub, "Done long ago", 1, status="done")
    await venture(hub, "Home Base", "live", 3, "HomeBase Services")
    await venture(hub, "Old Shop", "ended", 1)
    notes = Fake(
        Note("a", "Agent Hub - Index", ago(60)),
        Note("b", "Agent Hub - Decisions", ago(40)),
        Note("c", "fresh-thing", ago(8)),  # 6 days behind: fine
        Note("drive-1", "Something else entirely", ago(1)),
        Note("d", "Unrelated", ago(1), aliases=("Homebase services",)),
    )
    before = await written(hub)
    out = await gaps.compare(hub.db, notes, NOW)
    assert out["subjects"] == 5 and out["why"] is None
    assert [g["subject"] for g in out["no_note"]] == ["FlowMetric"]
    [old] = out["old"]
    assert (old["subject"], old["note_id"], old["days_behind"]) == ("Agent Hub", "b", 39)
    assert await written(hub) == before  # read only


async def test_one_project_known_in_three_places_is_one_subject(hub: Hub):
    await venture(hub, "Home Base", "live", 9)
    await team(hub, "home-base", "Home Base Rebuild", 5)
    await goal(hub, "HomeBase", 1)
    [s] = await gaps.subjects(hub.db)
    assert s.kinds == ["venture", "team", "goal"] and s.last == ago(1)


async def test_the_work_on_its_cards_is_its_activity(hub: Hub):
    await team(hub, "flow", "FlowMetric", 90)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('m','room-general','system','task','x','x')"
        )
        await c.execute(
            "INSERT INTO tasks(message_id, team_id, updated_at) VALUES ('m','flow',?)",
            (facts.iso(ago(1)),),
        )
    out = await gaps.compare(hub.db, Fake(Note("a", "FlowMetric", ago(80))), NOW)
    assert out["old"][0]["days_behind"] == 79


async def test_a_note_without_a_date_is_not_called_old(hub: Hub):
    await team(hub, "flow", "FlowMetric", 1)
    out = await gaps.compare(hub.db, Fake(Note("a", "FlowMetric", None)), NOW)
    assert out["no_note"] == [] and out["old"] == []


@pytest.mark.parametrize(
    "answer,why",
    [
        (BrainFetchError("unreachable"), "not reachable"),
        (TimeoutError(), "in time"),
        ({"nodes": [{"id": "a", "title": "A"}], "truncated": {"nodes": True}}, "all of its notes"),
        ({"nodes": [], "truncated": {"nodes": False}}, "all of its notes"),
        ({}, "all of its notes"),
    ],
)
async def test_when_the_notes_cannot_be_read_nothing_is_called_missing(hub: Hub, answer, why):
    await team(hub, "flow", "FlowMetric", 1)

    async def call(tool, args):
        assert tool == "graph_snapshot"
        if isinstance(answer, BaseException):
            raise answer
        return answer

    out = await gaps.compare(hub.db, GraphNotes(call), NOW)
    assert out["no_note"] == [] and out["old"] == [] and why in out["why"]


async def test_the_graphs_answer_is_read_as_it_is(hub: Hub):
    async def call(tool, args):
        note = {"id": "a", "title": "FlowMetric", "modified": "2026-11-20T10:00:00Z", "url": None}
        return {"nodes": [note], "stubs": [], "truncated": {"nodes": False}}

    assert await GraphNotes(call).all() == [
        Note("a", "FlowMetric", datetime(2026, 11, 20, 10, tzinfo=UTC))
    ]


async def test_one_look_a_day_and_one_line_a_week(hub: Hub):
    await team(hub, "flow", "FlowMetric", 1)
    notes, said = Fake(Note("x", "Other", ago(1))), []
    for hours in range(0, 24 * 15, 6):
        now = NOW + timedelta(hours=hours)
        await gaps.look(hub.db, notes, now, TZ)
        text = (await digest.build(hub.db, at=now))["text"]
        assert text.count("Brain, ") <= 1
        if "Brain, no note: FlowMetric." in text:
            said.append(now.astimezone(TZ).date())
    assert notes.asked == 16  # days, not turns
    days = sorted(set(said))
    assert [(d - days[0]).days for d in days] == [0, 7, 14]


async def test_it_says_when_it_could_not_look_and_tries_again_within_the_day(hub: Hub):
    notes = Fake(why="brain-mcp did not answer in time")
    assert await gaps.look(hub.db, notes, NOW, TZ) is False
    assert "could not be compared" in await gaps.digest_line(hub.db, NOW)
    notes.why, notes.notes = None, [Note("x", "Other", NOW)]
    assert await gaps.look(hub.db, notes, NOW + timedelta(hours=1), TZ) is True
    assert await gaps.digest_line(hub.db, NOW + timedelta(hours=1)) == ""


async def test_off_by_default_and_by_hand_for_the_owner_only(hub: Hub):
    await team(hub, "flow", "FlowMetric", 1)
    hub.app.state.brain_notes = Fake(Note("x", "Other", ago(1)))
    got = await hub.client.get("/v1/brain/gaps", headers=hub.h(hub.admin))
    assert got.status_code == 200 and got.json()["no_note"][0]["subject"] == "FlowMetric"
    other = await hub.make("w1")
    assert (await hub.client.get("/v1/brain/gaps", headers=hub.h(other))).status_code == 403
    assert hub.app.state.settings.brain_gaps == "off"
    assert "Brain" not in (await digest.build(hub.db))["text"]

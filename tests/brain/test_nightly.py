"""TASK-239: the nightly row, its alarms and the owner notice: numbers and ids only, one notice per kind per week."""

from __future__ import annotations

import datetime as dt
import json

import pytest

from brain import nightly
from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.mcp import admin
from brain.rebuild_diff import MemoryGraph
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph

NOW = dt.datetime(2026, 11, 26, 3, 30, tzinfo=dt.UTC)


def note(**kw):
    return {"title": "SECRET-TITLE", "type": "note", "domain": "business", "status": None, "summary": "SECRET-SUMMARY",
            "modified_time": "2026-11-01T00:00:00Z", **kw}  # fmt: skip


def row(day: str, orphan=10.0, dead=1.0, found=0, tokens=100):
    return {"day": day, "orphan_pct": orphan, "dead_link_pct": dead, "open_findings": {"orphan": found},
            "index_tokens_total": tokens}  # fmt: skip


def day(back: int) -> str:
    return (NOW.date() - dt.timedelta(days=back)).isoformat()


def kinds(history, today):
    return [k for k, _ in nightly.alarms(history, today)]


def test_each_alarm_has_its_line_and_needs_its_history():
    quiet = row(day(0))
    assert kinds([], quiet) == [] and kinds([row(day(7))], quiet) == []
    assert kinds([row(day(7))], row(day(0), orphan=15.0)) == ["orphans"]
    assert kinds([row(day(7))], row(day(0), orphan=14.9)) == []
    assert kinds([row(day(3), orphan=0)], row(day(0), orphan=50)) == []  # not a week old yet
    assert kinds([], row(day(0), dead=5.0)) == [] and kinds([], row(day(0), dead=5.1)) == [
        "dead_links"
    ]
    assert kinds([], row(day(0), found=40)) == [] and kinds([], row(day(0), found=41)) == [
        "findings"
    ]
    rising = [row(day(7 * n), tokens=100 - n) for n in (4, 3, 2, 1)]
    assert kinds(rising, row(day(0), tokens=100)) == ["index_tokens"]
    assert (
        kinds(rising[1:], row(day(0), tokens=100)) == []
    )  # three weeks of history is not four rises
    flat = [*rising[:-1], row(day(7), tokens=100)]
    assert kinds(flat, row(day(0), tokens=100)) == []


def test_numbers_are_counts_not_text():
    notes = {"a": note(), "b": note(status="superseded"), "c": note(domain="personal/deen")}
    got = nightly.graph_numbers(
        notes, [("a", "LINKS_TO", "b", None), ("a", "LINKS_TO", None, "nope")]
    )
    assert (got["notes"], got["links"], got["orphan_pct"], got["dead_link_pct"]) == (
        3,
        1,
        33.3,
        50.0,
    )
    assert (
        set(got["index_tokens"]) == {"business", "personal/deen"} and got["index_tokens_total"] > 0
    )
    assert "SECRET" not in json.dumps(got)


async def test_a_night_compares_records_one_row_and_tells_with_ids_only(tmp_path):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    nid = drive.add_file("SECRET-NAME.md", "SECRET-BODY", root)
    path = str(tmp_path / "indexer.db")
    state = await IndexerState.open(path)
    live = MemoryGraph(strict=False)
    await Indexer(drive, live, await IndexerState.open(":memory:"), root).bootstrap()
    graph = FakeGraph()
    graph.view = ({nid: note()}, [("a", "LINKS_TO", None, "x")])
    told: list = []

    async def notify(kind, numbers, ids):
        told.append((kind, numbers, ids))
        return True

    async def night(snapshot):
        async def snap():
            return snapshot

        graph.snapshot = snap  # type: ignore[attr-defined]
        return await nightly.run(drive=drive, graph=graph, state=state, root_id=root, strict=False, state_path=path,
                                 usage_db=str(tmp_path / "no-usage.db"), notify=notify, now=NOW)  # fmt: skip

    same = (dict(live.notes), set().union(*live.edges.values()))
    got = await night(same)
    assert got["rebuild_differences"] == 0 and got["errors"] == [] and told == []
    got = await night(({}, set()))  # the live graph lost the note
    assert got["rebuild_differences"] == 1
    assert told == [("rebuild_diff", {"value": 1}, [nid])]
    assert "SECRET" not in json.dumps([got, told])
    stored = await state.scorecards(14)
    assert [r["day"] for r in stored] == ["2026-11-26"]  # the same day is one row
    assert (
        admin.scorecard_rows(path)[0]["notes"] == 1
        and admin.scorecard_rows(str(tmp_path / "none.db")) == []
    )
    told.clear()
    graph.snapshot = None  # type: ignore[attr-defined]
    broken = await nightly.run(drive=drive, graph=graph, state=state, root_id=root, strict=False, state_path=path,
                               usage_db=str(tmp_path / "no-usage.db"), notify=notify, now=NOW)  # fmt: skip
    assert (
        broken["errors"] == ["rebuild_diff:TypeError"]
        and ("nightly_failed", {"value": 1}, []) in told
    )
    await state.reset()  # a rebuild keeps the history
    assert len(await state.scorecards(14)) == 1
    await state.close()


async def _night(tmp_path, drive, root, notify, **how):
    state = await IndexerState.open(str(tmp_path / "indexer.db"))
    graph = FakeGraph()

    async def snap():
        return ({}, set())

    graph.snapshot = snap  # type: ignore[attr-defined]
    try:
        return await nightly.run(drive=drive, graph=graph, state=state, root_id=root, strict=False,
                                 state_path=str(tmp_path / "indexer.db"), usage_db=str(tmp_path / "no.db"),
                                 notify=notify, now=NOW, **how)  # fmt: skip
    finally:
        await state.close()


@pytest.mark.parametrize("timeouts, errors", [(1, []), (2, ["rebuild_diff:TimeoutError"])])
async def test_a_rebuild_that_times_out_is_tried_once_more(tmp_path, monkeypatch, timeouts, errors):
    left = [timeouts]
    real = nightly.rebuild_diff.build_in_memory

    async def flaky(*a):
        if left[0]:
            left[0] -= 1
            raise TimeoutError
        return await real(*a)

    monkeypatch.setattr(nightly.rebuild_diff, "build_in_memory", flaky)
    drive = FakeDrive()

    async def notify(kind, numbers, ids):
        return True

    got = await _night(tmp_path, drive, drive.add_folder("Brain"), notify)
    assert got["errors"] == errors


async def test_a_night_with_no_hub_says_so_in_its_row(tmp_path):
    drive = FakeDrive()

    async def notify(kind, numbers, ids):
        return False

    root = drive.add_folder("Brain")
    got = await _night(tmp_path, drive, root, notify, can_tell=False)
    assert got["errors"] == ["notices:not_configured"]


async def test_run_live_without_a_hub_logs_it_as_an_error_and_stays_awake(monkeypatch, caplog):
    import brain.service
    from brain.config import BrainSettings

    async def no_build(settings):
        raise RuntimeError("stop here")

    monkeypatch.setattr(brain.service, "build", no_build)
    spawned: list = []

    class Proc:
        def __init__(self, argv, **kw):
            spawned.append(argv)

        def terminate(self):
            spawned.append("terminated")

        def wait(self):
            pass

    monkeypatch.setattr(nightly.subprocess, "Popen", Proc)
    monkeypatch.setattr(nightly.sys, "platform", "darwin")
    monkeypatch.setattr(nightly.os.path, "exists", lambda p: True)
    with pytest.raises(RuntimeError):
        await nightly.run_live(
            BrainSettings(_env_file=None, hub_url="", hub_token_file=""), "no.db"  # type: ignore[call-arg]
        )  # type: ignore[call-arg]
    assert any(r.levelname == "ERROR" and "NO NOTICES" in r.message for r in caplog.records)
    assert spawned[0][:4] == [nightly.CAFFEINATE, "-i", "-s", "-w"] and spawned[-1] == "terminated"


@pytest.mark.parametrize("slept, errors", [(5.0, []), (900.0, ["ran_during_sleep"])])
async def test_a_night_the_mac_slept_through_says_so(tmp_path, monkeypatch, slept, errors):
    clock = iter([100.0, 100.0 + slept])
    monkeypatch.setattr(nightly, "slept_total", lambda: next(clock))
    drive = FakeDrive()

    async def notify(kind, numbers, ids):
        return True

    got = await _night(tmp_path, drive, drive.add_folder("Brain"), notify)
    assert got["errors"] == errors

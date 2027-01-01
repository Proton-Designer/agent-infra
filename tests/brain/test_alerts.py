import asyncio
import json
import os

import httpx
from typer.testing import CliRunner

from brain.alerts import REPEAT_S, Alerts
from brain.cli import app
from brain.drive import AuthExpired, DriveError, FakeDrive
from brain.events import HubEvents
from brain.indexer import Indexer
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph


class Sink:
    """What the hub was asked: (kind, value). `up` False = it does not take it."""

    def __init__(self):
        self.said: list[tuple[str, float]] = []
        self.up = True

    async def notice(self, kind, numbers, ids):
        if self.up:
            self.said.append((kind, numbers["value"]))
        return self.up


def test_nothing_to_import_here_but_the_constants():
    assert REPEAT_S == 3600.0


async def test_auth_expired_is_said_once_an_hour_then_ended():
    t = {"now": 0.0}
    sink = Sink()
    a = Alerts(sink, clock=lambda: t["now"])
    await a.auth_expired()
    await a.auth_expired()
    t["now"] += 1800
    await a.auth_expired()
    assert sink.said == [("auth_expired", 1)]
    t["now"] += 1801  # more than an hour after the first
    await a.auth_expired()
    assert len(sink.said) == 2
    await a.recovered()
    await a.recovered()  # nothing to end any more
    assert sink.said[2:] == [("recovered", 0)]


async def test_generic_failures_alarm_only_after_the_threshold():
    sink = Sink()
    a = Alerts(sink)
    await a.poll_failed(1)
    await a.poll_failed(2)
    assert sink.said == []
    await a.poll_failed(3)
    await a.poll_failed(4)
    assert sink.said == [("polling_failed", 3)]


async def test_what_the_hub_did_not_take_is_said_again():
    sink = Sink()
    a = Alerts(sink)
    sink.up = False
    await a.auth_expired()
    await a.recovered()
    sink.up = True
    await a.auth_expired()  # not held back by the hour: it was never taken
    sink.up = False
    await a.recovered()
    sink.up = True
    await a.recovered()
    assert sink.said == [("auth_expired", 1), ("recovered", 0)]


async def test_a_restarted_indexer_ends_the_alarm_of_its_last_life():
    sink = Sink()
    a = Alerts(sink)
    await a.recovered()  # the first good poll after a start
    await a.recovered()
    assert sink.said == [("recovered", 0)]


async def test_a_broken_sink_never_breaks_the_caller():
    class Broken:
        async def notice(self, kind, numbers, ids):
            raise RuntimeError("hub down")

    a = Alerts(Broken())
    await a.auth_expired()
    await a.recovered()


async def run_loop(idx, polls: int, after_sleep=None):
    stop = asyncio.Event()
    n = {"v": 0}

    async def sleep(_):
        n["v"] += 1
        if after_sleep:
            after_sleep(n["v"])
        if n["v"] >= polls:
            stop.set()

    idx.sleep = sleep
    await idx.run_forever(stop)


async def test_indexer_loop_alerts_on_expired_credentials_and_on_recovery():
    class Flaky(FakeDrive):
        expired = True

        async def get_start_page_token(self):
            if self.expired:
                raise AuthExpired("invalid_grant ZZSecretTitle")
            return await super().get_start_page_token()

    drive = Flaky()
    root = drive.add_folder("Brain")
    drive.add_file("ZZSecretTitle.md", "x", root)
    state = await IndexerState.open(":memory:")
    sink = Sink()
    idx = Indexer(drive, FakeGraph(), state, root, alerts=Alerts(sink))

    def after(n):
        if n == 3:
            drive.expired = False  # `brain auth` was run

    await run_loop(idx, 5, after)  # polls 1-3 fail (one alert, no repeats), poll 4 recovers
    assert sink.said == [("auth_expired", 1), ("recovered", 0)]  # nothing of the note or the error
    await state.close()


async def test_indexer_loop_alerts_when_polling_keeps_failing():
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    state = await IndexerState.open(":memory:")
    await Indexer(drive, FakeGraph(), state, root).bootstrap()
    sink = Sink()
    idx = Indexer(drive, FakeGraph(), state, root, alerts=Alerts(sink))
    await idx.load()
    drive.fail_next("list_changes", 400, "badRequest", times=50)  # non-retryable, not a token error
    await run_loop(idx, 4)
    assert sink.said == [("polling_failed", 3)]
    assert isinstance(DriveError(400), Exception)
    await state.close()


async def test_a_notice_is_a_kind_and_a_number(tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("ahk_t\n")
    os.chmod(tok, 0o600)
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={})

    ev = HubEvents(
        "http://hub", str(tok), httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    await Alerts(ev).auth_expired()
    assert seen[0].url.raw_path == b"/v1/brain/notices"
    assert json.loads(seen[0].content) == {"kind": "auth_expired", "ids": [], "value": 1}
    await ev.close()


# ---------------------------------------------------------------- brain rebuild (CLI)
def test_cli_rebuild_drops_the_graph_and_recrawls(monkeypatch):
    drive = FakeDrive()
    root = drive.add_folder("Brain")
    drive.add_file("A.md", "a", root)
    drive.add_file("B.md", "b", drive.add_folder("Area", root))
    graph = FakeGraph()

    async def fake_build(settings):
        state = await IndexerState.open(":memory:")
        await state.set("page_token", "stale-token")  # an old run existed
        return Indexer(drive, graph, state, root), graph, state, None, drive

    monkeypatch.setattr("brain.cli.build", fake_build)
    r = CliRunner().invoke(app, ["rebuild"])
    assert r.exit_code == 0 and "rebuilt: " in r.output and "0 errors" in r.output
    assert ("clear_all", "") in graph.log  # dropped first
    assert graph.titles() == {"A", "B"} and ("close", "") in graph.log

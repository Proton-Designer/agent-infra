"""W2-3: waking Codex through its app-server, against a FAKE app-server on a loopback port: steer while a turn runs, start when
idle, never into a waiting prompt, acknowledged = delivered, nobody there = the tmux doorbell. Protocol as documented at
https://developers.openai.com/codex/app-server (a real `codex app-server` is not installed here)."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from typing import Any

import pytest
from websockets.asyncio.server import serve

from hub_node import codex
from hub_node.actions import TMUX_TEXT, Rejected, Resolved, plan
from hub_node.client import HubNode
from tests.hub_node.test_client import AGENT, SESSION, W1, FakeRunner, home, settings  # noqa: F401

pytestmark = pytest.mark.asyncio


class Fake:
    def __init__(
        self, status=None, threads=("thr_1",), turn="inProgress", steer_fails=False, noise=False
    ):
        self.status = status or {"type": "idle"}
        self.threads, self.turn, self.steer_fails, self.noise = (
            list(threads),
            turn,
            steer_fails,
            noise,
        )
        self.got: list[dict[str, Any]] = []
        self.auth: str | None = None

    async def handle(self, ws):
        self.auth = ws.request.headers.get("Authorization")
        async for raw in ws:
            m = json.loads(raw)
            self.got.append(m)
            method, ident = m.get("method"), m.get("id")
            if ident is None:
                continue
            if self.noise:  # a notification, and a request of the server's own with the SAME id: neither is our answer
                await ws.send(json.dumps({"method": "thread/status/changed", "params": {}}))
                await ws.send(
                    json.dumps(
                        {
                            "method": "item/commandExecution/requestApproval",
                            "id": ident,
                            "params": {},
                        }
                    )
                )
            result: dict[str, Any] = {}
            if method == "thread/loaded/list":
                result = {"data": self.threads}
            elif method == "thread/read":
                result = {"thread": {"id": m["params"]["threadId"], "status": self.status}}
            elif method == "thread/turns/list":
                result = {"data": [{"id": "turn_7", "status": self.turn}]}
            elif method == "turn/steer" and self.steer_fails:
                await ws.send(
                    json.dumps(
                        {"id": ident, "error": {"code": -32600, "message": "no active turn"}}
                    )
                )
                continue
            await ws.send(json.dumps({"id": ident, "result": result}))

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [m.get("params", {}) for m in self.got if m.get("method") == method]


@asynccontextmanager
async def app_server(**kw):
    fake = Fake(**kw)
    async with serve(fake.handle, "127.0.0.1", 0) as server:
        yield fake, next(iter(server.sockets)).getsockname()[1]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_an_idle_thread_gets_turn_start_with_the_fixed_line_only():
    async with app_server() as (fake, port):
        assert await codex.poke(port, None) is None
    assert [m.get("method") for m in fake.got] == [
        "initialize",
        "initialized",
        "thread/loaded/list",
        "thread/read",
        "turn/start",
    ]
    [start] = fake.sent("turn/start")
    assert start == {"threadId": "thr_1", "input": [{"type": "text", "text": TMUX_TEXT}]}


async def test_a_running_turn_is_steered_and_a_turn_that_just_ended_gets_a_new_one():
    active = {"type": "active", "activeFlags": []}
    async with app_server(status=active, noise=True) as (fake, port):
        assert await codex.poke(port, "thr_9") is None
    [steer] = fake.sent("turn/steer")
    assert (
        steer["expectedTurnId"] == "turn_7"
        and steer["threadId"] == "thr_9"
        and fake.sent("turn/start") == []
    )
    assert all(
        "result" not in m for m in fake.got
    )  # the server's approval request was never answered
    for kw in ({"steer_fails": True}, {"turn": "completed"}):
        async with app_server(status=active, **kw) as (fake, port):
            assert await codex.poke(port, "thr_9") is None
        assert len(fake.sent("turn/start")) == 1, kw


@pytest.mark.parametrize(
    "kw,code",
    [
        (
            {"status": {"type": "active", "activeFlags": ["waitingOnApproval"]}},
            "codex_waiting_on_user",
        ),
        ({"status": {"type": "notLoaded"}}, "codex_not_loaded"),
        ({"status": {"type": "systemError"}}, "codex_bad_state"),
        ({"threads": ()}, "codex_no_thread"),
        ({"threads": ("a", "b")}, "codex_no_thread"),
    ],
)
async def test_nothing_is_started_when_it_should_not_be(kw, code):
    async with app_server(**kw) as (fake, port):
        assert await codex.poke(port, None) == code
    assert fake.sent("turn/start") == [] and fake.sent("turn/steer") == []


async def test_nobody_there_and_a_server_that_never_answers():
    assert await codex.poke(free_port(), None) == codex.UNREACHABLE

    async def mute(ws):
        async for _ in ws:
            pass

    async with serve(mute, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        assert await codex.poke(port, None, timeout_s=0.5) == "codex_protocol_error"


def req(port: int, **target):
    return {"id": W1, "action": "codex", "agent_id": AGENT, "target": {"port": port, **target}}


async def test_the_node_acks_with_ok_and_sends_the_token_from_its_own_file(home, tmp_path):  # noqa: F811
    token = tmp_path.resolve() / "ws.token"
    token.write_text("cap-token\n")
    token.chmod(0o600)
    runner = FakeRunner()
    async with app_server() as (fake, port):
        node = HubNode(settings(home, codex_token_file=str(token)), lambda: "tok", runner)
        assert await node.execute(req(port, session_id=SESSION)) == {
            "type": "wake_result",
            "id": W1,
            "ok": True,
        }
    assert (
        fake.auth == "Bearer cap-token" and runner.calls == []
    )  # acknowledged: no typing anywhere


async def test_no_app_server_falls_back_to_the_tmux_doorbell_of_that_session(home):  # noqa: F811
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "tok", runner)
    res = await node.execute(req(free_port(), session_id=SESSION))
    assert res == {"type": "wake_result", "id": W1, "ok": True}
    typed = [c[0] for c in runner.calls if "set-buffer" in c[0]]
    assert len(typed) == 1 and TMUX_TEXT in typed[0] and "%12" in typed[0]
    alone = HubNode(settings(home), lambda: "tok", FakeRunner())
    assert (await alone.execute(req(free_port())))["error"] == codex.UNREACHABLE


async def test_a_session_waiting_on_its_user_is_never_typed_into(home):  # noqa: F811
    runner = FakeRunner()
    async with app_server(status={"type": "active", "activeFlags": ["waitingOnApproval"]}) as (
        _,
        port,
    ):
        node = HubNode(settings(home), lambda: "tok", runner)
        res = await node.execute(req(port, session_id=SESSION))
    assert res["ok"] is False and res["error"] == "codex_waiting_on_user" and runner.calls == []


@pytest.mark.parametrize(
    "target,code",
    [
        ({"port": 80}, "bad_port"),
        ({"port": "4500"}, "bad_port"),
        ({"port": True}, "bad_port"),
        ({"port": 4500, "host": "10.0.0.1"}, "bad_target"),
        ({"port": 4500, "thread_id": "a b"}, "bad_thread_id"),
        ({"port": 4500, "session_id": "../x"}, "bad_session_id"),
    ],
)
async def test_the_node_takes_no_host_and_no_odd_values_from_the_hub(home, target, code):  # noqa: F811
    def never(*a: object) -> Resolved:
        raise AssertionError("a refused target must not reach the session registry")

    with pytest.raises(Rejected) as no:
        plan(
            {"id": W1, "action": "codex", "agent_id": AGENT, "target": target},
            settings(home).binaries,
            never,
        )
    assert no.value.code == code and codex.HOST == "127.0.0.1"


@pytest.mark.parametrize(
    "status,code",
    [(401, "codex_auth_rejected"), (403, "codex_auth_rejected"), (500, "codex_handshake_rejected")],
)
async def test_a_server_that_refuses_the_handshake_is_never_followed_by_typing(home, status, code):  # noqa: F811
    async def never(ws):
        raise AssertionError("no connection should be accepted")

    def refuse(connection, request):
        return connection.respond(status, "no")

    async with serve(never, "127.0.0.1", 0, process_request=refuse) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        runner = FakeRunner()
        res = await HubNode(settings(home), lambda: "tok", runner).execute(
            req(port, session_id=SESSION)
        )
    assert res["ok"] is False and res["error"] == code and runner.calls == []


async def test_a_handshake_that_times_out_falls_back_like_a_refused_connection(home):  # noqa: F811
    held: list[asyncio.StreamWriter] = []

    async def silent(reader, writer):
        held.append(writer)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await codex.poke(port, None, timeout_s=0.5) == codex.UNREACHABLE
        runner = FakeRunner()
        node = HubNode(settings(home, codex_timeout_s=0.5), lambda: "tok", runner)
        assert (await node.execute(req(port, session_id=SESSION)))["ok"] is True
        assert any("set-buffer" in c[0] for c in runner.calls)
    finally:
        for w in held:
            w.close()
        server.close()

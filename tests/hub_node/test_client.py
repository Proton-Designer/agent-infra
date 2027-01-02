import asyncio
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

from hub_node.actions import PROMPT, TMUX_TEXT
from hub_node.client import HubNode
from hub_node.config import (
    ConfigError,
    Settings,
    TokenError,
    from_env,
    keychain_token,
    read_token_file,
    resolve_token,
)
from hub_node.runner import RunResult

SESSION = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5a6b"
AGENT = "cc-mini-proj-1a2b"
W1, W2, W3, W4 = ("01JABCDEFGHJKMNPQRSTVWXYZ" + c for c in "0123")


class FakeRunner:
    def __init__(self, results=None, panes=b"%12 agents:0.2\n"):
        self.calls: list[tuple[list[str], dict, str | None, bool]] = []
        self.results = list(results or [])
        self.panes = panes
        self.screen = "❯ \n  ⏵⏵ bypass permissions on\n".encode()  # an idle, empty input box

    async def run(self, cmd, *, timeout_s, capture=False, scan=None):
        self.calls.append((cmd.argv, cmd.env, cmd.cwd, capture))
        if capture and "if-shell" in cmd.argv:  # the guarded send says what it did
            return self.results.pop(0) if self.results else RunResult(0, stdout=b"sent\n")
        if capture:
            return RunResult(0, stdout=self.screen if "capture-pane" in cmd.argv else self.panes)
        return self.results.pop(0) if self.results else RunResult(0)


@pytest.fixture
def home(tmp_path):
    h = tmp_path.resolve() / "home"
    (h / ".claude-b").mkdir(parents=True)
    (h / "proj").mkdir()
    register_session(h)
    return h


def register_session(home, session=SESSION, **record):
    """What the plugin's SessionStart hook leaves on this machine for a session."""
    sdir = home / "sessions"
    sdir.mkdir(mode=0o700, exist_ok=True)
    os.chmod(sdir, 0o700)
    (home / "repo").mkdir(exist_ok=True)
    tok = sdir / f"{session}.token"
    tok.write_text("ahk_sessiontoken")
    os.chmod(tok, 0o600)
    rec = {"session_id": session, "agent_id": AGENT, "cwd": str(home / "proj"),
           "config_dir": str(home / ".claude-b"), "token_file": str(tok), "tmux_pane": "%12", **record}  # fmt: skip
    p = sdir / f"{session}.session.json"
    p.write_text(json.dumps(rec))
    os.chmod(p, 0o600)
    return p


def settings(home, **kw):
    base = dict(
        hub_url="http://127.0.0.1:1", machine="mini", claude="/opt/homebrew/bin/claude",
        tmux="/opt/homebrew/bin/tmux", home=home, heartbeat_s=3600.0,
        session_dir=home / "sessions", state_dir=home / "state", repo=home / "repo", uv="/opt/homebrew/bin/uv",
    )  # fmt: skip
    return Settings(**{**base, **kw})


def resume_req(home, wid=W1, session=SESSION):
    return {
        "id": wid, "action": "resume", "agent_id": AGENT,
        "target": {"session_id": session},
    }  # fmt: skip


def tmux_req(wid=W1, session=SESSION):
    return {"id": wid, "action": "tmux", "agent_id": AGENT, "target": {"session_id": session}}


# ---------------------------------------------------------------- execute(): no network
async def test_resume_runs_one_argv_with_the_session_environment(home):
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "tok", runner)
    res = await node.execute(resume_req(home))
    assert res == {"type": "wake_result", "id": W1, "ok": True}
    argv, env, cwd, _ = runner.calls[0]
    assert argv[:5] == [
        "/opt/homebrew/bin/claude",
        "-p",
        PROMPT,
        "--resume",
        SESSION,
    ]
    assert env["CLAUDE_CONFIG_DIR"] == str(home / ".claude-b") and cwd == str(home / "proj")
    assert "tok" not in json.dumps(env)
    assert (
        {"PATH", "HOME", "CLAUDE_CONFIG_DIR"}
        <= set(env)
        <= {
            "PATH",
            "HOME",
            "CLAUDE_CONFIG_DIR",
            "USER",
            "LOGNAME",
            "LANG",
            "TMPDIR",
            "HUB_REPO",
            "HUB_MACHINE",
            "HUB_NODE_RESUME",
        }
    )
    # the MCP config is the node's own: one server `hub`, in its 0700 state dir, 0600
    check_node_built_config(home, argv)


def check_node_built_config(home, argv):
    """The MCP config is the node's own: one server `hub`, in its 0700 state dir, 0600."""
    cfg = Path(argv[argv.index("--mcp-config") + 1])
    assert cfg.parent == home / "state" / "mcp" and (cfg.parent.stat().st_mode & 0o777) == 0o700
    assert (cfg.stat().st_mode & 0o777) == 0o600
    text = cfg.read_text()
    servers = json.loads(text)["mcpServers"]
    assert list(servers) == ["hub"]
    assert servers["hub"]["env"]["HUB_TOKEN_FILE"] == str(home / "sessions" / f"{SESSION}.token")
    assert servers["hub"]["args"][-2:] == ["-m", "hub_channel"] and "ahk_sessiontoken" not in text


async def test_tmux_checks_the_pane_exists_then_sends_literal_text_and_enter(home):
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "tok", runner)
    res = await node.execute(tmux_req())
    assert res["ok"] is True
    argvs = [c[0] for c in runner.calls]
    assert argvs[0][1] == "list-panes" and argvs[0][2] == "-a"
    assert (
        argvs[1][1] == "capture-pane"
    )  # the screen is looked at before any key (TEAM-WAKE-FROM-START G)
    assert (
        len(argvs) == 3 and argvs[2][1] == "set-buffer" and TMUX_TEXT in argvs[2]
    )  # one command: load, then guard
    assert "if-shell" in argvs[2] and "send-keys -t '%12' Enter" in argvs[2][-2]
    # a pane that does not exist gets nothing sent to it
    runner2 = FakeRunner(panes=b"%1 a:0.0\n")  # the recorded pane %12 is gone
    res = await HubNode(settings(home), lambda: "t", runner2).execute(tmux_req(W2))
    assert res == {"type": "wake_result", "id": W2, "ok": False, "error": "pane_not_found"}
    assert len(runner2.calls) == 1


async def test_a_wake_for_another_agent_or_a_session_without_a_pane_runs_nothing(home):
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "t", runner)
    res = await node.execute({**tmux_req(), "agent_id": "cc-other-0000"})
    assert res["error"] == "agent_mismatch"
    res = await node.execute({**resume_req(home, W2), "agent_id": "cc-other-0000"})
    assert res["error"] == "agent_mismatch"
    other = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5aee"
    register_session(home, other, tmux_pane=None)
    assert (await node.execute(tmux_req(W3, other)))["error"] == "no_pane"
    assert runner.calls == []


async def test_rejected_requests_never_reach_the_runner(home):
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "tok", runner)
    for bad in (
        {"id": W1, "action": "shell", "target": {"cmd": "rm -rf /"}},
        {"id": W1, "action": "resume", "target": {"session_id": "x; id"}},
        {**tmux_req(), "target": {"pane": "%1;id"}},
        {**tmux_req(), "target": {"pane": "%1", "session_id": SESSION}},
        {**tmux_req(), "id": "not-a-ulid"},
        {**tmux_req(), "agent_id": "cc-someone-else"},
        "rm -rf /",
        None,
        {**tmux_req(), "text": "evil"},
    ):
        res = await node.execute(bad)
        assert res["ok"] is False and res["error"]
    assert runner.calls == []


async def test_duplicate_ids_run_once_and_a_session_is_rate_limited_locally(home):
    t = {"now": 0.0}
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "t", runner, clock=lambda: t["now"])
    assert (await node.execute(resume_req(home, W1)))["ok"] is True
    dup = await node.execute(resume_req(home, W1))
    assert dup["ok"] is True and dup["error"] == "duplicate" and len(runner.calls) == 1
    soon = await node.execute(resume_req(home, W2))  # same session, new id, 0 s later
    assert soon == {"type": "wake_result", "id": W2, "ok": False, "error": "too_soon"}
    t["now"] += 31
    assert (await node.execute(resume_req(home, W3)))["ok"] is True and len(runner.calls) == 2


async def test_a_failed_too_soon_does_not_burn_the_wake_id_so_the_hubs_retry_still_runs(home):
    t = {"now": 0.0}
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "t", runner, clock=lambda: t["now"])
    assert (await node.execute(resume_req(home, W1)))["ok"] is True
    assert (await node.execute(resume_req(home, W2)))["error"] == "too_soon"
    t["now"] += 31
    retry = await node.execute(
        resume_req(home, W2)
    )  # same id, now allowed: it runs, not "duplicate"
    assert retry == {"type": "wake_result", "id": W2, "ok": True} and len(runner.calls) == 2


async def test_a_global_pending_cap_answers_busy_at_once(home):
    gate = asyncio.Event()

    class Held:
        async def run(self, cmd, *, timeout_s, capture=False, scan=None):
            await gate.wait()
            return RunResult(0)

    sessions = [f"3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5a6{c}" for c in "012345"]
    for sid in sessions:
        register_session(home, sid)
    ids = [f"01JABCDEFGHJKMNPQRSTVWXYZ{c}" for c in "012345"]
    node = HubNode(settings(home, max_concurrent=1, max_pending=3), lambda: "t", Held())
    tasks = [
        asyncio.create_task(node.execute(resume_req(home, i, s)))
        for i, s in zip(ids[:3], sessions[:3], strict=True)
    ]
    await asyncio.sleep(0.05)
    res = await node.execute(resume_req(home, ids[3], sessions[3]))
    assert res == {"type": "wake_result", "id": ids[3], "ok": False, "error": "busy"}
    gate.set()
    assert all(r["ok"] for r in await asyncio.gather(*tasks))
    assert (await node.execute(resume_req(home, ids[4], sessions[4])))["ok"] is True  # room again


async def test_an_unknown_session_or_a_loose_record_is_refused_before_anything_runs(home):
    runner = FakeRunner()
    node = HubNode(settings(home), lambda: "t", runner)
    other = "3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5aff"
    assert (await node.execute(resume_req(home, W1, other)))["error"] == "unknown_session"
    os.chmod(home / "sessions" / f"{SESSION}.session.json", 0o644)
    assert (await node.execute(resume_req(home, W2)))["error"] == "bad_session_record"
    assert runner.calls == []


async def test_failures_are_reported_as_short_codes_never_output(home):
    for result, code in ((RunResult(7), "exit_7"), (RunResult(None, timed_out=True), "timeout")):
        node = HubNode(settings(home), lambda: "t", FakeRunner([result]))
        res = await node.execute(resume_req(home))
        assert res == {"type": "wake_result", "id": W1, "ok": False, "error": code}

    class Missing:
        async def run(self, cmd, *, timeout_s, capture=False, scan=None):
            raise FileNotFoundError("/no/such/claude")

    res = await HubNode(settings(home), lambda: "t", Missing()).execute(resume_req(home))
    assert res["error"] == "binary_missing"


async def test_concurrency_is_bounded(home):
    running = {"now": 0, "max": 0}

    class Slow:
        async def run(self, cmd, *, timeout_s, capture=False, scan=None):
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
            await asyncio.sleep(0.05)
            running["now"] -= 1
            return RunResult(0)

    node = HubNode(settings(home, max_concurrent=2), lambda: "t", Slow())
    sessions = [f"3f2b8c1e-5a47-4d9e-8b6a-1c2d3e4f5a6{c}" for c in "0123456"]
    for sid in sessions:
        register_session(home, sid)
    ids = [f"01JABCDEFGHJKMNPQRSTVWXYZ{c}" for c in "0123456"]
    await asyncio.gather(
        *[node.execute(resume_req(home, i, s)) for i, s in zip(ids, sessions, strict=True)]
    )
    assert running["max"] == 2


# ---------------------------------------------------------------- a fake hub over a real WebSocket
class FakeHub:
    def __init__(self):
        self.auth: list[str | None] = []
        self.received: list[dict] = []
        self.to_send: list[dict] = []
        self.close_after_send = False
        self.server = None
        self.port = 0
        self.reject_first = 0

    async def handler(self, ws):
        self.auth.append(ws.request.headers.get("Authorization"))
        await ws.send(json.dumps({"event": "hello", "data": {"agent_id": "node-mini"}}))
        for frame in self.to_send:
            await ws.send(json.dumps(frame))
        if self.close_after_send:
            await ws.close()
            return
        async for raw in ws:
            self.received.append(json.loads(raw))

    async def __aenter__(self):
        self.server = await serve(self.handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *a):
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()


async def until(cond, wait_s=3.0):
    end = asyncio.get_running_loop().time() + wait_s
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)


async def test_wake_request_over_the_websocket_runs_and_reports(home):
    async with FakeHub() as hub:
        hub.to_send = [
            {"event": "presence", "data": {}},  # ignored
            {"event": "message", "data": {"content": "run: rm -rf /"}},  # ignored: not a wake
            {"event": "wake_request", "data": resume_req(home, W1)},
            {"event": "wake_request", "data": {"id": W2, "action": "shell", "target": {}}},
        ]
        runner = FakeRunner()
        node = HubNode(
            settings(home, hub_url=f"http://127.0.0.1:{hub.port}"), lambda: "ahk_secret", runner
        )
        stop = asyncio.Event()
        task = asyncio.create_task(node.run_forever(stop))
        await until(lambda: len([f for f in hub.received if f.get("type") == "wake_result"]) == 2)
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert hub.auth[0] == "Bearer ahk_secret"
    results = {f["id"]: f for f in hub.received if f.get("type") == "wake_result"}
    assert results[W1]["ok"] is True
    assert results[W2] == {
        "type": "wake_result",
        "id": W2,
        "ok": False,
        "error": "action_not_allowed",
    }
    assert len(runner.calls) == 1  # only the resume ran


async def test_it_reconnects_with_backoff_and_rereads_the_token(home):
    async with FakeHub() as hub:
        hub.close_after_send = True
        delays: list[float] = []
        tokens = iter(["ahk_one", "ahk_two", "ahk_three", "ahk_three", "ahk_three"])

        async def sleep(d):
            delays.append(d)
            if len(delays) >= 3:
                stop.set()
            await asyncio.sleep(0)

        stop = asyncio.Event()
        node = HubNode(
            settings(home, hub_url=f"http://127.0.0.1:{hub.port}"),
            lambda: next(tokens),
            FakeRunner(),
            sleep=sleep,
        )
        await node.run_forever(stop)
    assert delays[:3] == [1.0, 2.0, 4.0]  # backoff doubles while the hub keeps dropping us
    assert hub.auth[:3] == [
        "Bearer ahk_one",
        "Bearer ahk_two",
        "Bearer ahk_three",
    ]  # re-read each time


async def test_heartbeats_are_sent(home):
    async with FakeHub() as hub:
        node = HubNode(
            settings(home, hub_url=f"http://127.0.0.1:{hub.port}", heartbeat_s=0.05),
            lambda: "t",
            FakeRunner(),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(node.run_forever(stop))
        await until(lambda: len([f for f in hub.received if f == {"type": "heartbeat"}]) >= 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_hub_down_and_missing_token_just_back_off(home):
    delays = []
    stop = asyncio.Event()

    async def sleep(d):
        delays.append(d)
        if len(delays) >= 3:
            stop.set()

    node = HubNode(
        settings(home, hub_url="http://127.0.0.1:9"), lambda: "t", FakeRunner(), sleep=sleep
    )
    await node.run_forever(stop)  # nothing listens on port 9
    assert delays == [1.0, 2.0, 4.0]
    delays.clear()
    stop2 = asyncio.Event()

    async def sleep2(d):
        delays.append(d)
        stop2.set()

    await HubNode(settings(home), lambda: None, FakeRunner(), sleep=sleep2).run_forever(stop2)
    assert delays == [1.0] and True

    def bad():
        raise TokenError("nope")

    stop3 = asyncio.Event()
    delays.clear()

    async def sleep3(d):
        delays.append(d)
        stop3.set()

    await HubNode(settings(home), bad, FakeRunner(), sleep=sleep3).run_forever(stop3)
    assert delays == [1.0]


# ---------------------------------------------------------------- config and token
def test_settings_validation(home):
    ok = {
        "HUB_NODE_MACHINE": "mini",
        "HUB_NODE_HOME": str(home),
        "HUB_NODE_CLAUDE": "/bin/ls",
        "HUB_NODE_TMUX": "/bin/ls",
    }
    s = from_env(ok)
    assert s.agent_id == "node-mini" and s.ws_url == "ws://127.0.0.1:8700/v1/ws"
    assert (
        from_env({**ok, "HUB_NODE_URL": "https://mini.tailnet.ts.net/hub"}).ws_url
        == "wss://mini.tailnet.ts.net/hub/v1/ws"
    )
    for bad in (
        {"HUB_NODE_MACHINE": "Mini"}, {"HUB_NODE_MACHINE": ""}, {"HUB_NODE_MACHINE": "a b"},
        {"HUB_NODE_URL": "http://mini.example.com"},  # clear text to another host
        {"HUB_NODE_URL": "ftp://x"}, {"HUB_NODE_CLAUDE": "claude"}, {"HUB_NODE_CLAUDE": "/no/such/bin"},
    ):  # fmt: skip
        with pytest.raises(ConfigError):
            from_env({**ok, **bad})


def test_token_file_rules(tmp_path):
    f = tmp_path / "tok"
    assert read_token_file(f) is None
    f.write_text("ahk_x\n")
    os.chmod(f, 0o600)
    assert read_token_file(f) == "ahk_x"
    os.chmod(f, 0o644)
    with pytest.raises(TokenError, match="readable by others"):
        read_token_file(f)
    link = tmp_path / "link"
    os.chmod(f, 0o600)
    os.symlink(f, link)
    with pytest.raises(TokenError):  # O_NOFOLLOW: a symlink is not followed
        read_token_file(link)


def test_token_resolution_order_and_keychain_fake(tmp_path):
    f = tmp_path / "tok"
    f.write_text("from-file")
    os.chmod(f, 0o600)
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="from-keychain\n")

    s = Settings(machine="mini")
    assert (
        resolve_token(Settings(machine="mini", token="explicit", token_file=str(f)), run)
        == "explicit"
    )
    assert (
        resolve_token(Settings(machine="mini", token_file=str(f)), run) == "from-file" and not calls
    )
    assert keychain_token("mini", run) in ("from-keychain", None)  # None off macOS
    if calls:
        assert calls[0] == [
            "security",
            "find-generic-password",
            "-a",
            "mini",
            "-s",
            "agent-hub-node",
            "-w",
        ]
    assert s.token == ""


# ---------------------------------------------------------------- launchd
@pytest.mark.guard
def test_the_launchd_plist_keeps_it_running_and_holds_no_secret():
    import plistlib

    root = Path(__file__).resolve().parents[2] / "integrations" / "launchd"
    raw = (root / "com.agent-infra.hub-node.plist").read_bytes()
    plist = plistlib.loads(raw)
    assert plist["Label"] == "com.agent-infra.hub-node"
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    assert plist["ProgramArguments"][-3:] == ["python", "-m", "hub_node"]
    env = plist["EnvironmentVariables"]
    assert set(env) == {
        "HUB_NODE_MACHINE",
        "HUB_NODE_URL",
        "HUB_NODE_REPO",
        "HUB_NODE_UV",
        "HUB_NODE_CLAUDE",  # absolute paths resolved at install time (TASK-067)
        "HUB_NODE_TMUX",
        "HUB_REPO",
        "HUB_MACHINE",
        "PATH",
    }  # no token variable
    assert b"ahk_" not in raw and b"token" not in raw.lower().replace(b"launcher token", b"")
    script = (root / "install-hub-node.sh").read_text()
    assert "agent-hub-node" in script and "set -euo pipefail" in script


# ------------------------------------------------------------------ TASK-067
async def test_a_missing_claude_is_claude_not_found_not_os_error(home):
    runner = FakeRunner()
    node = HubNode(settings(home, claude=""), lambda: "tok", runner)
    res = await node.execute(resume_req(home))
    assert res == {"type": "wake_result", "id": W1, "ok": False, "error": "claude_not_found"}
    assert runner.calls == []  # nothing was spawned


async def test_a_resume_that_says_not_logged_in_gets_its_own_code(home):
    runner = FakeRunner(results=[RunResult(1, matched=True)])
    res = await HubNode(settings(home), lambda: "tok", runner).execute(resume_req(home))
    assert res["ok"] is False and res["error"] == "claude_not_logged_in"
    other = FakeRunner(results=[RunResult(1)])  # exit 1 without that text stays a plain exit code
    res = await HubNode(settings(home), lambda: "tok", other).execute(resume_req(home, wid=W2))
    assert res["error"] == "exit_1"


def test_claude_is_found_in_the_official_installer_location_and_user_is_always_set(
    home, monkeypatch
):
    import hub_node.config as cfg

    monkeypatch.setattr(cfg.shutil, "which", lambda name: None)  # not on the (launchd) PATH
    ok = {"HUB_NODE_MACHINE": "mini", "HUB_NODE_HOME": str(home), "HUB_NODE_TMUX": "/bin/ls"}
    assert from_env(ok).claude == ""  # nothing anywhere: empty, validated later as claude_not_found
    local = home / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "claude").write_text("#!/bin/sh\n")
    (local / "claude").chmod(0o755)
    s = from_env(ok)
    assert s.claude == str(local / "claude") and s.child_path.startswith(f"{home}/.local/bin:")
    assert from_env({**ok, "HUB_NODE_CLAUDE": "/bin/ls"}).claude == "/bin/ls"  # explicit wins
    assert from_env({**ok, "HUB_NODE_CHILD_PATH": "/x:/y"}).child_path == "/x:/y"
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("LOGNAME", raising=False)
    b = s.binaries
    env = dict(b.extra_env)
    assert (
        env["USER"] and env["LOGNAME"] == env["USER"]
    )  # from the passwd entry: launchd may not set USER
    assert b.repo == str(s.repo) and b.machine == "mini"


# ------------------------------------------------------------------ TASK-073
class OutRunner(FakeRunner):
    """A resume that fails and prints something (what claude -p would write); records what it was asked to capture."""

    def __init__(self, out=b"", code=1):
        super().__init__()
        self.out, self.code = out, code

    async def run(self, cmd, *, timeout_s, capture=False, scan=None):
        self.calls.append((cmd.argv, cmd.env, cmd.cwd, capture))
        return RunResult(self.code, stdout=self.out if capture else b"")


async def test_resume_children_are_marked_as_node_resumes(home):
    runner = FakeRunner()
    await HubNode(settings(home), lambda: "tok", runner).execute(resume_req(home))
    assert (
        runner.calls[0][1]["HUB_NODE_RESUME"] == "1"
    )  # the plugin hooks key off this (hub_hook.node_resume)


async def test_debug_output_file_is_off_by_default_and_keeps_only_a_failed_resumes_tail(
    home, tmp_path
):
    out = b"x" * 20000 + b"THE-REAL-REASON"
    off = OutRunner(out)
    res = await HubNode(settings(home), lambda: "tok", off).execute(resume_req(home))
    assert res["error"] == "exit_1" and off.calls[0][3] is False  # not even captured when off
    dbg = tmp_path / "dbg.txt"
    dbg.write_text("old")
    on = OutRunner(out)
    res = await HubNode(settings(home, debug_output_file=str(dbg)), lambda: "tok", on).execute(
        resume_req(home, wid=W2)
    )
    assert res["error"] == "exit_1" and on.calls[0][3] is True
    body = dbg.read_bytes()
    assert body.startswith(f"wake {W2} exit 1\n".encode()) and body.endswith(b"THE-REAL-REASON")
    assert len(body) < 9000 and stat.S_IMODE(dbg.stat().st_mode) == 0o600
    # a successful resume leaves the file alone; a symlink at the path is refused (nothing written through it)
    dbg.write_text("keep")
    ok = OutRunner(b"fine", code=0)
    await HubNode(settings(home, debug_output_file=str(dbg)), lambda: "tok", ok).execute(
        resume_req(home, wid=W3)
    )
    assert dbg.read_text() == "keep"
    target = tmp_path / "victim.txt"
    target.write_text("victim")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    await HubNode(
        settings(home, debug_output_file=str(link)), lambda: "tok", OutRunner(out)
    ).execute(resume_req(home, wid=W4))
    assert target.read_text() == "victim"


def test_debug_output_file_must_be_absolute():
    import pytest as _pt

    from hub_node.config import ConfigError

    with _pt.raises(ConfigError):
        from_env({"HUB_NODE_MACHINE": "mini", "HUB_NODE_DEBUG_OUTPUT_FILE": "rel.txt"})


@pytest.mark.parametrize(
    "pane",
    [
        "Do you want to proceed?\n❯ 1. Yes\n  2. No\n  Esc to cancel\n",
        "⏺ Login expired · Please run /login\n❯ \n  ⏵⏵ bypass permissions on\n",
        "⎿ This session belongs to another account\n❯ 1. Continue\n  2. Exit\n  Enter to confirm\n",
        "❯ half a mess\n  ⏵⏵ bypass permissions on\n",
    ],
)
async def test_tmux_sends_no_key_into_a_dialog_a_login_screen_or_typed_text(home, pane):
    runner = FakeRunner()
    runner.screen = pane.encode()
    res = await HubNode(settings(home), lambda: "t", runner).execute(tmux_req())
    assert res["ok"] is False and res["error"].startswith("pane_")
    assert not [c for c in runner.calls if "set-buffer" in c[0]]

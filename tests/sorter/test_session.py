"""ClaudeSorter against a made-up `claude`: what it is started with, and every way it can misbehave. The real one is never
called."""

from __future__ import annotations

import asyncio
import json
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.sorter import prompt, session
from hub.sorter.ports import Batch, Conversation
from hub.sorter.session import ClaudeSorter, SorterDown
from tests.sorter.conftest import Message, answer

WORD = "ZEBRAQUARTZ"

SCRIPT = """#!{python} -I
import json, os, subprocess, sys, time
rec = {record!r}
env = dict(x.split("=", 1) for x in open("/proc/self/environ").read().split("\\0") if x) \\
    if os.path.exists("/proc/self/environ") else dict(os.environ)
given = sys.stdin.read() if {reads} else ""
n = len(os.listdir(rec))
with open(os.path.join(rec, "%03d.json" % n), "w") as f:
    json.dump(dict(argv=sys.argv[1:], env=env, stdin=given, cwd=os.getcwd(), here=os.listdir("."),
                   pid=os.getpid(), start=time.time()), f)
{body}
"""


def ok(answers, **more) -> str:
    out = {"type": "result", "subtype": "success", "is_error": False, "result": "done",
           "structured_output": {"answers": answers}, **more}  # fmt: skip
    return f"print({json.dumps(json.dumps(out))})"


def failed(result: str, code: int = 1, **more) -> str:
    out = {"type": "result", "subtype": "success", "is_error": True, "result": result, **more}
    return f"print({json.dumps(json.dumps(out))}); sys.exit({code})"


class Fake:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.record = folder / "record"
        self.record.mkdir()
        self.path = folder / "claude"

    def make(self, body: str, *, reads: bool = True, timeout_s: float = 30) -> ClaudeSorter:
        self.path.write_text(
            SCRIPT.format(python=sys.executable, record=str(self.record), body=body, reads=reads)
        )
        self.path.chmod(0o755)
        return ClaudeSorter(str(self.path), "/accounts/sorting", timeout_s=timeout_s)

    def calls(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted(self.record.iterdir())]


@pytest.fixture
def fake(tmp_path) -> Fake:
    return Fake(tmp_path)


def gone(path: str) -> bool:
    return not Path(path).exists()


def batch(text: str = f"please send {WORD}") -> Batch:
    m = Message("mail", "m1", "t1", datetime(2027, 2, 10, tzinfo=UTC), "Dana", "Figures", text)
    return Batch(conversations=(Conversation(key="c1", messages=(m,), source_id="mail"),))


def alive(pid: int) -> bool:
    """`ps`, because macOS has no /proc: there a look into it would call every process dead."""
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")


def test_the_look_at_a_process_tells_the_two_apart():
    p = subprocess.Popen(["sleep", "60"])
    try:
        assert alive(p.pid)
    finally:
        p.kill()
        p.wait()
    assert not alive(p.pid)


async def test_how_it_is_started(fake, monkeypatch):
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "HUB_SECRET_THING",
    ):
        monkeypatch.setenv(key, "leak")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("USER", "somebody")  # macOS finds the sign-in in the Keychain by it
    got = await fake.make(ok([answer("c1")])).sort(batch())
    assert got == [answer("c1")]
    [call] = fake.calls()
    argv = call["argv"]
    assert argv[0] == "-p"
    pairs = {argv[i]: argv[i + 1] for i in range(len(argv) - 1)}
    assert pairs["--model"] == "haiku" and pairs["--output-format"] == "json"
    assert json.loads(pairs["--json-schema"]) == prompt.SCHEMA
    assert pairs["--system-prompt"] == prompt.SYSTEM
    assert pairs["--tools"] == "" and pairs["--disallowedTools"] == "mcp__*"
    for flag in ("--strict-mcp-config", "--safe-mode", "--restricted", "--disable-slash-commands",
                 "--no-chrome", "--no-session-persistence"):  # fmt: skip
        assert flag in argv
    assert "--bare" not in argv
    given = set(call["env"])
    if sys.platform == "darwin":  # macOS itself adds this one to every child
        given.discard("__CF_USER_TEXT_ENCODING")
    assert given == {"PATH", "HOME", "LANG", "TMPDIR", "CLAUDE_CONFIG_DIR", "USER"}
    assert call["env"]["CLAUDE_CONFIG_DIR"] == "/accounts/sorting"
    assert WORD in call["stdin"] and WORD not in json.dumps([argv, call["env"]])
    assert call["here"] == [] and call["cwd"] != str(Path.cwd())
    assert gone(call["cwd"]) and gone(call["env"]["TMPDIR"])


async def test_what_it_leaves_in_its_folders_is_removed(fake):
    body = 'open("note", "w").write(given); open(os.path.join(os.environ["TMPDIR"], "t"), "w").write(given)\n'
    await fake.make(body + ok([])).sort(batch())
    [call] = fake.calls()
    assert gone(str(Path(call["cwd"]).parent))


@pytest.mark.parametrize(
    "body,kind",
    [
        (failed("Claude AI usage limit reached|1800000000"), "limit"),
        (failed("You've hit your weekly limit"), "limit"),
        (failed("API Error: rate", api_error_status=429), "limit"),
        (failed("Invalid API key \u00b7 Please run /login"), "signed_out"),
        (failed("Not logged in"), "signed_out"),
        (failed("x", api_error_status=401), "signed_out"),
        (failed("API Error: Connection error."), "offline"),
        (failed("x", api_error_status=503), "offline"),
        (failed("something else went wrong"), "crash"),
        (failed("Connection error", code=0), "offline"),  # is_error with `subtype: success`
        ("sys.stderr.write('getaddrinfo ENOTFOUND api'); sys.exit(1)", "offline"),
        ("sys.exit(3)", "crash"),
        ("print('not json at all')", "crash"),
        ("print('[1, 2]')", "crash"),
        ("print('[' * 100000)", "crash"),
        (
            "print(json.dumps({'is_error': False, 'result': 'usage limit reached'}))",
            "crash",
        ),  # no structured_output
        (
            "print(json.dumps({'is_error': False, 'structured_output': {'answers': 'all'}}))",
            "crash",
        ),
        (
            "print(json.dumps({'structured_output': {'answers': []}}))",
            "crash",
        ),  # no is_error at all
        (ok([]) + "; sys.exit(1)", "crash"),
        ("sys.stdout.write('x' * 10_000_000)", "crash"),
    ],
)
async def test_how_it_fails(fake, body: str, kind: str, caplog):
    with pytest.raises(SorterDown) as e:
        await fake.make(body).sort(batch())
    assert e.value.kind == kind and not e.value.systemic
    assert str(e.value) == kind and e.value.__context__ is None and e.value.__cause__ is None
    assert WORD not in caplog.text


async def test_ten_megabytes_on_stderr_are_no_trouble(fake):
    body = "sys.stderr.write('y' * 10_000_000)\n" + ok([answer("c1")])
    assert await fake.make(body).sort(batch()) == [answer("c1")]


async def test_one_that_does_not_read_its_input(fake):
    got = await fake.make(ok([]), reads=False).sort(batch("x" * 1_000_000))
    assert got == []


async def test_one_that_hangs_is_killed_with_its_children(fake):
    body = (
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "open(os.path.join(rec, 'child'), 'w').write(str(p.pid))\n"
        "time.sleep(60)"
    )
    since = time.monotonic()
    with pytest.raises(SorterDown) as e:
        await fake.make(body, timeout_s=2).sort(batch())
    assert e.value.kind == "timeout" and time.monotonic() - since < 15
    child = int((fake.record / "child").read_text())
    (fake.record / "child").unlink()
    [call] = fake.calls()
    for pid in (child, call["pid"]):
        for _ in range(100):
            if not alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not alive(pid)


async def test_a_child_that_stays_behind_is_killed_and_does_not_hold_the_answer(fake):
    body = (
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "open(os.path.join(rec, 'child'), 'w').write(str(p.pid))\n" + ok([])
    )
    since = time.monotonic()
    assert await fake.make(body).sort(batch()) == []
    assert time.monotonic() - since < 15
    child = int((fake.record / "child").read_text())
    for _ in range(100):
        if not alive(child):
            break
        await asyncio.sleep(0.05)
    assert not alive(child)


async def test_cancelled_it_takes_the_process_along(fake):
    task = asyncio.create_task(fake.make("time.sleep(60)").sort(batch()))
    while not list(fake.record.iterdir()):  # noqa: ASYNC110
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    [call] = fake.calls()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        if not alive(call["pid"]):
            break
        await asyncio.sleep(0.05)
    assert not alive(call["pid"])


async def test_one_session_at_a_time(fake):
    sorter = fake.make(
        "time.sleep(0.4); open(os.path.join(rec, 'end%d' % os.getpid()), 'w').write(str(time.time()))\n"
        + ok([])
    )
    other = ClaudeSorter(sorter.binary, sorter.config_dir)
    await asyncio.gather(sorter.sort(batch()), other.sort(batch()))
    starts = sorted(json.loads(p.read_text())["start"] for p in fake.record.glob("*.json"))
    ends = sorted(float(p.read_text()) for p in fake.record.glob("end*"))
    assert starts[1] >= ends[0]


async def test_no_cli_at_all_is_no_fault_of_the_messages(tmp_path):
    with pytest.raises(SorterDown) as e:
        await ClaudeSorter(str(tmp_path / "nothing"), "/a").sort(batch())
    assert e.value.kind == "crash" and e.value.systemic


def test_the_time_limit():
    assert session.TIMEOUT_S == 120 and ClaudeSorter("claude", "/a").timeout_s == 120


async def test_the_default_folder_goes_unnamed_and_the_tokens_are_kept(fake, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    usage = {"input_tokens": 11, "cache_read_input_tokens": 1300, "output_tokens": 370}
    for folder, named in (
        (str(tmp_path / ".claude"), False),
        ("~/.claude", False),
        ("~/.claude-b", True),
    ):
        sorter = fake.make(ok([answer("c1")], usage=usage))
        sorter.config_dir = folder
        await sorter.sort(batch())
        env = fake.calls()[-1]["env"]
        assert ("CLAUDE_CONFIG_DIR" in env) is named
        assert not named or env["CLAUDE_CONFIG_DIR"] == str(tmp_path / ".claude-b")
        assert sorter.used == (1311, 370)


async def test_what_a_killed_hub_left_behind_is_ended_and_nothing_else(house):
    async def sleeper() -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec("sleep", "60", start_new_session=True)

    left, other = await sleeper(), await sleeper()
    try:
        # the hub before noted its session and was killed
        await house.sorting._began(left.pid)
        house.restart()
        await house.turn()
        assert await asyncio.wait_for(left.wait(), 5) == -signal.SIGKILL
        assert await house.rows("SELECT * FROM hub_state WHERE key='sorter_process'") == []
        # the number belongs to somebody else by now
        house.restart()
        noted = json.dumps({"pid": other.pid, "began": "Mon Jan 1 00:00:00 2024"})
        await house.state("sorter_process", noted)
        await house.turn()
        for odd in ("{}", "no json", '{"pid": 1, "began": "x"}', '{"pid": -1, "began": ""}'):
            house.restart()
            await house.state("sorter_process", odd)
            await house.turn()
        assert other.returncode is None and alive(other.pid)
    finally:
        for p in (left, other):
            if p.returncode is None:
                p.kill()
                await p.wait()


async def test_a_running_session_is_noted_and_the_note_goes_with_it(fake, house):
    noted: list[int] = []

    async def began(pid: int) -> None:
        await house.sorting._began(pid)
        [row] = await house.rows("SELECT value FROM hub_state WHERE key='sorter_process'")
        noted.append(json.loads(row["value"])["pid"])

    sorter = fake.make("time.sleep(0.5)\n" + ok([answer("c1")]))
    sorter.began = began
    house.sorting.make_sorter = lambda account: sorter
    await house.arrive("m1")
    await house.turn(timedelta(minutes=30))
    assert noted and [r["verdict"] for r in await house.results()] == ["task"]
    assert await house.rows("SELECT * FROM hub_state WHERE key='sorter_process'") == []

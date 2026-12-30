"""One short Claude Code session per batch (docs/board/DESIGN.md section 5): no tools, no MCP, no project settings, an empty
folder, an environment built from nothing, the messages on stdin, a time limit with a process-group kill, one at a time.

What the CLI says never goes to a log or an exception: only our own code word."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import tempfile
import weakref
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal, Protocol

from hub.sorter import prompt
from hub.sorter.ports import Batch

Kind = Literal["limit", "offline", "crash", "timeout", "signed_out"]
TIMEOUT_S = 120.0
MAX_OUT = 2 * 1024 * 1024  # an answer for a few conversations is a few KB
MAX_ERR = 64 * 1024
FLAGS = (
    "--tools", "", "--disallowedTools", "mcp__*", "--strict-mcp-config", "--safe-mode", "--restricted",
    "--disable-slash-commands", "--no-chrome", "--no-session-persistence",
)  # fmt: skip

_STATUS: dict[int, Kind] = {429: "limit", 401: "signed_out", 403: "signed_out", 529: "offline"}
# looked for only in the CLI's own report of a failure, never in an answer
_PATTERNS: tuple[tuple[Kind, re.Pattern[str]], ...] = (
    (
        "signed_out",
        re.compile(
            r"not logged in|please run /login|invalid api key|authentication_error|invalid authentication|"
            r"oauth token (?:has )?(?:expired|been revoked)",
            re.I,
        ),
    ),
    (
        "limit",
        re.compile(
            r"usage limit|limit reached|rate.?limit|hit your (?:\w+ )?limit|api error: 429", re.I
        ),
    ),
    (
        "offline",
        re.compile(
            r"connection error|unable to connect|ENOTFOUND|ECONNREFUSED|ECONNRESET|ETIMEDOUT|EAI_AGAIN|"
            r"ENETUNREACH|fetch failed|overloaded|api error: 5\d\d",
            re.I,
        ),
    ),
)


class SorterDown(Exception):
    """No answer. `systemic`: the session could not be had at all, whatever was in the batch."""

    def __init__(self, kind: Kind, *, systemic: bool = False) -> None:
        super().__init__(kind)
        self.kind: Kind = kind
        self.systemic = systemic


class Sorter(Protocol):
    async def sort(self, batch: Batch) -> list[dict[str, Any]]:
        """Raw, not yet believed. Raises SorterDown."""
        ...


_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _lock() -> asyncio.Lock:
    return _locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


async def born(pid: int) -> str | None:
    """When a process that leads its own group began, as `ps` says it. None: there is no such process."""
    try:
        ps = await asyncio.create_subprocess_exec(
            "ps", "-o", "pgid=,lstart=", "-p", str(pid),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "TZ": "UTC"},
        )  # fmt: skip
        out, _ = await asyncio.wait_for(ps.communicate(), 5)
    except (OSError, TimeoutError):
        return None
    group, _, began = " ".join(out.decode("ascii", "replace").split()).partition(" ")
    return began if group == str(pid) and began else None


async def end_left(pid: int, began: str) -> bool:
    """Ends a session a hub that died left behind: this very process and its group, never one that only has its number now."""
    if pid <= 1 or not began or await born(pid) != began:
        return False
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class ClaudeSorter:
    def __init__(
        self,
        binary: str,
        config_dir: str,
        *,
        timeout_s: float = TIMEOUT_S,
        began: Callable[[int], Awaitable[None]] | None = None,  # told the process id of a session
    ) -> None:
        self.binary, self.config_dir, self.timeout_s = binary, config_dir, timeout_s
        self.began = began
        self.used: tuple[int, int] | None = None  # tokens in and out of the last session

    async def sort(self, batch: Batch) -> list[dict[str, Any]]:
        async with _lock():
            self.used = None
            code, out, err = await self._run(prompt.render(batch).encode())
        self.used = _used(_json(out))
        return _read(code, out, err)

    def command(self) -> list[str]:
        return [
            self.binary, "-p", "--model", "haiku", "--output-format", "json",
            "--json-schema", json.dumps(prompt.SCHEMA, separators=(",", ":")),
            "--system-prompt", prompt.SYSTEM, *FLAGS,
        ]  # fmt: skip

    async def _run(self, given: bytes) -> tuple[int, bytes, bytes]:
        base = tempfile.mkdtemp(prefix="hub-sort-")
        try:
            work, tmp = os.path.join(base, "work"), os.path.join(base, "tmp")
            os.mkdir(work)
            os.mkdir(tmp)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", base),
                "LANG": os.environ.get("LANG", "en_US.UTF-8"),
                "TMPDIR": tmp,
            }
            # the default folder must go unnamed: told its own default, claude says "Not logged in" (measured on the Mini)
            if folder := _named(self.config_dir, env["HOME"]):
                env["CLAUDE_CONFIG_DIR"] = folder
            if user := os.environ.get("USER"):  # macOS finds the sign-in in the Keychain by it
                env["USER"] = user
            return await self._process(given, work, env)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    async def _process(
        self, given: bytes, cwd: str, env: dict[str, str]
    ) -> tuple[int, bytes, bytes]:
        failed = False
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=True,  # its own process group: all of it can be killed
            )
        except (OSError, ValueError):
            failed = True
        if failed:
            raise SorterDown("crash", systemic=True)
        assert proc.stdin and proc.stdout and proc.stderr
        out, err = bytearray(), bytearray()
        flood = asyncio.Event()
        tasks = [
            asyncio.create_task(_feed(proc.stdin, given)),
            asyncio.create_task(_drain(proc.stdout, out, MAX_OUT, flood)),
            asyncio.create_task(_drain(proc.stderr, err, MAX_ERR, None)),
        ]
        late = False
        try:
            if self.began is not None:
                await self.began(proc.pid)
            until = asyncio.get_running_loop().time() + self.timeout_s
            # not proc.wait(): that also waits for the pipes, which a child of the CLI may hold open
            while proc.returncode is None and not flood.is_set():
                if asyncio.get_running_loop().time() >= until:
                    late = True
                    break
                await asyncio.sleep(0.02)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # also what it left running
            except (ProcessLookupError, PermissionError):
                pass
            _, left = await asyncio.wait(tasks, timeout=5)
            for t in left:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except TimeoutError:
                pass
            # or the pipes are only closed when the object is collected, maybe after the loop is gone
            proc._transport.close()  # type: ignore[attr-defined]  # noqa: SLF001
        if late:
            raise SorterDown("timeout")
        if flood.is_set():
            raise SorterDown("crash")
        return proc.returncode if proc.returncode is not None else -1, bytes(out), bytes(err)


async def _feed(stdin: asyncio.StreamWriter, given: bytes) -> None:
    try:
        stdin.write(given)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        stdin.close()


async def _drain(
    stream: asyncio.StreamReader, into: bytearray, limit: int, flood: asyncio.Event | None
) -> None:
    while chunk := await stream.read(65536):
        if len(into) + len(chunk) > limit:
            if flood is not None:
                flood.set()
                return
            chunk = chunk[: limit - len(into)]  # the rest is read and thrown away
        into += chunk


def _json(out: bytes) -> dict[str, Any] | None:
    try:
        got = json.loads(out.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None
    return got if isinstance(got, dict) else None


def _named(config_dir: str, home: str) -> str | None:
    """The folder claude has to be told, None for the one it takes by itself."""
    folder = Path(config_dir).expanduser()
    return None if folder.resolve() == (Path(home) / ".claude").resolve() else str(folder)


def _used(got: dict[str, Any] | None) -> tuple[int, int] | None:
    usage = got.get("usage") if got else None
    if not isinstance(usage, dict):
        return None

    def n(key: str) -> int:
        value = usage.get(key)
        return value if isinstance(value, int) and 0 <= value < 10**9 else 0

    cached = n("cache_creation_input_tokens") + n("cache_read_input_tokens")
    return n("input_tokens") + cached, n("output_tokens")


def _read(code: int, out: bytes, err: bytes) -> list[dict[str, Any]]:
    """`is_error` before the result: an API error still says `subtype: success`. No structured output = no answer."""
    got = _json(out)
    if code != 0 or (got is not None and got.get("is_error") is not False):
        raise SorterDown(_why(got, out, err))
    answer = got.get("structured_output") if got else None
    answers = answer.get("answers") if isinstance(answer, dict) else None
    if not isinstance(answers, list):
        raise SorterDown("crash")
    return answers


def _why(got: dict[str, Any] | None, out: bytes, err: bytes) -> Kind:
    status = got.get("api_error_status") if got else None
    if isinstance(status, int) and status in _STATUS:
        return _STATUS[status]
    said = err.decode("utf-8", "replace")
    if got is None:
        said += out[:MAX_ERR].decode("utf-8", "replace")
    elif isinstance(got.get("result"), str):
        said += "\n" + got["result"][:MAX_ERR]
    for kind, pattern in _PATTERNS:
        if pattern.search(said):
            return kind
    if isinstance(status, int) and status >= 500:
        return "offline"
    return "crash"

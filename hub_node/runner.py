"""Run argv lists. No shell, no stdin, output discarded (a wake never reads or logs content)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from dataclasses import dataclass
from typing import Protocol

from hub_node.actions import Command


@dataclass(frozen=True)
class RunResult:
    returncode: int | None  # None: killed after the timeout
    timed_out: bool = False
    stdout: bytes = b""  # only filled when capture=True (tmux pane listing)


class Runner(Protocol):
    async def run(self, cmd: Command, *, timeout_s: float, capture: bool = False) -> RunResult: ...


class SubprocessRunner:
    async def run(self, cmd: Command, *, timeout_s: float, capture: bool = False) -> RunResult:
        proc = await asyncio.create_subprocess_exec(
            *cmd.argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=cmd.env,  # exactly this: the node's own environment (its token) is not inherited
            cwd=cmd.cwd,
            start_new_session=True,  # own process group so a timeout kills the whole tree
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            return RunResult(None, timed_out=True)
        except asyncio.CancelledError:  # shutting down: do not leave the child tree running
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
        return RunResult(proc.returncode, stdout=out or b"")

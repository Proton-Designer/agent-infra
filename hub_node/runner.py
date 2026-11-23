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
    matched: bool = (
        False  # `scan` text was seen in the child's output (the output itself is dropped)
    )


class Runner(Protocol):
    async def run(
        self, cmd: Command, *, timeout_s: float, capture: bool = False, scan: bytes | None = None
    ) -> RunResult: ...


class SubprocessRunner:
    async def run(
        self, cmd: Command, *, timeout_s: float, capture: bool = False, scan: bytes | None = None
    ) -> RunResult:
        """`scan`: look for this text (case-insensitive) in the child's stdout+stderr and report only whether it was
        seen: the output is read through a bounded buffer and thrown away, never logged or returned."""
        piped = capture or scan is not None
        proc = await asyncio.create_subprocess_exec(
            *cmd.argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if piped else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.STDOUT if scan is not None else asyncio.subprocess.DEVNULL,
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
        out = out or b""
        matched = scan is not None and scan.lower() in out[:65536].lower()
        return RunResult(proc.returncode, stdout=out if capture else b"", matched=matched)

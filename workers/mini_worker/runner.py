"""Running the agent: a small protocol, the real Claude Agent SDK runner, and the outcome type."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Outcome:
    ok: bool
    text: str = ""  # the agent's final answer (only when ok)
    code: str = (
        ""  # short content-free reason when not ok: error_max_turns, agent_error, timeout...
    )
    cost_usd: float | None = None
    turns: int | None = None


class AgentRunner(Protocol):
    async def run(self, prompt: str, options: dict[str, Any]) -> Outcome: ...


class SdkRunner:
    """claude-agent-sdk `query()` with the options built in options.py. The import is lazy so the
    package (and its bundled CLI) is only needed where the worker really runs."""

    async def run(self, prompt: str, options: dict[str, Any]) -> Outcome:
        import claude_agent_sdk as sdk  # pyright: ignore[reportMissingImports]

        opts = sdk.ClaudeAgentOptions(**options)
        final: Any = None
        async for message in sdk.query(prompt=prompt, options=opts):
            if type(message).__name__ == "ResultMessage":
                final = message
        if final is None:
            return Outcome(False, code="no_result")
        subtype = str(getattr(final, "subtype", "") or "")
        cost = getattr(final, "total_cost_usd", None)
        turns = getattr(final, "num_turns", None)
        if getattr(final, "is_error", False) or subtype not in ("", "success"):
            return Outcome(False, code=(subtype or "agent_error")[:40], cost_usd=cost, turns=turns)
        text = str(getattr(final, "result", "") or "").strip()
        if not text:
            return Outcome(False, code="empty_result", cost_usd=cost, turns=turns)
        return Outcome(True, text=text, cost_usd=cost, turns=turns)


async def run_with_timeout(
    runner: AgentRunner, prompt: str, options: dict[str, Any], timeout_s: float
) -> Outcome:
    try:
        async with asyncio.timeout(timeout_s):
            return await runner.run(prompt, options)
    except TimeoutError:
        return Outcome(False, code="timeout")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # never let an SDK/CLI failure kill the loop; the class name is enough
        return Outcome(False, code=f"agent_error_{type(e).__name__}"[:40])

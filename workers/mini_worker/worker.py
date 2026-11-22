"""The worker loop. One task at a time. Task text is untrusted peer content: it goes to the agent
only inside the escaped <task> element, and is never logged, put in presence, or in task notes."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from workers.mini_worker.config import Settings
from workers.mini_worker.hubapi import HubApi, HubError
from workers.mini_worker.options import build_prompt, sdk_kwargs
from workers.mini_worker.runner import AgentRunner, Outcome, run_with_timeout

log = logging.getLogger("mini_worker")

WORK_QUEUE = "#work-queue"
MAX_RESULT_CHARS = 12_000


def is_task_for_me(env: dict[str, Any], me: str) -> bool:
    """A task message from someone else, posted to #work-queue or sent to me as a DM."""
    if env.get("kind") != "task" or (env.get("from") or {}).get("id") == me:
        return False
    room = str(env.get("room", ""))
    return room == WORK_QUEUE or room.startswith("dm:")


class Worker:
    def __init__(
        self,
        settings: Settings,
        hub: HubApi,
        runner: AgentRunner,
        token_source: Callable[[], str | None],
        api_env: dict[str, str] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.s, self.hub, self.runner, self._token, self.api_env = (
            settings,
            hub,
            runner,
            token_source,
            api_env or {},
        )
        self.clock, self.sleep = clock, sleep
        self._started: deque[float] = deque()
        self.handled = 0

    def _budget_left(self) -> bool:
        now = self.clock()
        while self._started and self._started[0] <= now - 3600:
            self._started.popleft()
        return len(self._started) < self.s.max_tasks_per_hour

    async def handle(self, env: dict[str, Any]) -> str:
        """Process one message. Returns what happened: skipped | rate_limited | lost_race |
        completed | failed. Never raises for hub/agent problems."""
        if not is_task_for_me(env, self.s.agent_id):
            return "skipped"
        task_id, sender = str(env["id"]), str((env.get("from") or {}).get("id", ""))
        spec = (env.get("data") or {}).get("task") or {}
        if not self._budget_left():
            log.warning("task budget exhausted, leaving it for later", extra={"task_id": task_id})
            return "rate_limited"
        try:
            await self.hub.claim(task_id)  # atomic: exactly one worker wins, the rest get 409
        except HubError as e:
            log.info("not claimed", extra={"task_id": task_id, "status": e.status, "code": e.code})
            return "lost_race"
        self._started.append(self.clock())
        self.handled += 1
        log.info("claimed", extra={"task_id": task_id, "from": sender})
        outcome = Outcome(False, code="worker_error")
        try:
            await self.hub.set_status("busy", f"task {task_id}")  # an id, never the task text
            prompt = build_prompt(
                task_id,
                sender,
                str(spec.get("title", ""))[:300],
                str(spec.get("spec", "")),
                spec.get("inputs"),
            )
            outcome = await run_with_timeout(
                self.runner,
                prompt,
                sdk_kwargs(self.s, self._token() or "", self.api_env),
                self.s.task_timeout_s,
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                self._finish(task_id, sender, Outcome(False, code="worker_stopped"))
            )
            raise
        except HubError as e:
            outcome = Outcome(False, code=f"hub_{e.status}")
        await self._finish(task_id, sender, outcome)
        return "completed" if outcome.ok else "failed"

    async def _finish(self, task_id: str, sender: str, outcome: Outcome) -> None:
        """Report, then go idle. Each step is best effort: a failure in one must not skip the next."""
        result_ref: str | None = None
        if outcome.ok:
            try:
                body = outcome.text[:MAX_RESULT_CHARS]
                mid = await self.hub.dm(
                    sender, body, {"task": {"id": task_id, "state": "completed"}}
                )
                result_ref = f"hub:message:{mid}"
            except HubError as e:
                log.warning("result DM failed", extra={"task_id": task_id, "status": e.status})
        try:
            if outcome.ok and result_ref:
                await self.hub.update(task_id, "completed", "result sent by DM", result_ref)
            else:
                code = outcome.code if not outcome.ok else "result_not_delivered"
                await self.hub.update(task_id, "failed", code[:80], None)
        except HubError as e:
            log.warning("task update failed", extra={"task_id": task_id, "status": e.status})
        try:
            await self.hub.set_status("idle", None)
        except HubError:
            pass
        log.info(
            "task finished",
            extra={
                "task_id": task_id,
                "ok": outcome.ok,
                "code": outcome.code,
                "cost_usd": outcome.cost_usd,
                "turns": outcome.turns,
            },
        )

    async def run(self) -> None:
        """Process the unread backlog first (tasks that arrived while we were down), then
        long-poll with a cursor. The read cursor is advanced after each batch so a restart does not
        redo finished work; claiming is atomic so a duplicate is harmless anyway."""
        cursor: int | None = None
        delay = 1.0
        while True:
            try:
                res = await self.hub.inbox(cursor, self.s.wait_s)
                delay = 1.0
                msgs = [m for m in res.get("messages", []) if isinstance(m, dict) and "id" in m]
                for env in msgs:
                    await self.handle(env)
                if res.get("next_since") is not None:
                    cursor = max(cursor or 0, int(res["next_since"]))
                    if msgs:
                        try:
                            await self.hub.mark_read(cursor)
                        except HubError:
                            pass
            except asyncio.CancelledError:
                raise
            except HubError as e:
                log.warning("hub unavailable", extra={"status": e.status, "code": e.code})
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)
            except Exception as e:  # a bug must not end an always-on worker
                log.error("loop error", extra={"error": type(e).__name__})
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)

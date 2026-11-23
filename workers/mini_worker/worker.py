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
from workers.mini_worker.ledger import RunLedger
from workers.mini_worker.options import build_prompt, is_owner_task, sdk_kwargs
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
        ledger: RunLedger | None = None,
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
        self.ledger = ledger  # persisted daily run cap; None = no run cap (tests that do not care)
        self._started: deque[float] = deque()
        self._spent: deque[tuple[float, float]] = deque()  # (finished at, usd) for the daily cap
        self.handled = 0

    def _budget_left(self) -> bool:
        now = self.clock()
        while self._started and self._started[0] <= now - 3600:
            self._started.popleft()
        while self._spent and self._spent[0][0] <= now - 86400:
            self._spent.popleft()
        spent = sum(c for _, c in self._spent)
        # a task may cost up to max_budget_usd: do not start one that could break the daily cap
        return (
            len(self._started) < self.s.max_tasks_per_hour
            and (self.ledger is None or self.ledger.allowed())
            and spent + self.s.max_budget_usd <= self.s.max_usd_per_day
        )

    async def handle(self, env: dict[str, Any]) -> str:
        """Process one message. Returns what happened: skipped | rate_limited | lost_race |
        completed | failed. Never raises for hub/agent problems."""
        if not is_task_for_me(env, self.s.agent_id):
            return "skipped"
        task_id, sender = str(env["id"]), str((env.get("from") or {}).get("id", ""))
        if self.s.allowed_senders and sender not in self.s.allowed_senders:
            return "skipped"  # not on the allow list: left for another worker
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
        if self.ledger is not None:
            self.ledger.record()  # counted when it starts: a crash mid-run still counts against the day
        self.handled += 1
        log.info("claimed", extra={"task_id": task_id, "from": sender})
        outcome = Outcome(False, code="worker_error")
        try:
            await self.hub.set_status("busy", f"task {task_id}")  # an id, never the task text
            prompt = build_prompt(
                task_id,
                sender,
                str(spec.get("title", ""))[:300],
                str(spec.get("spec", ""))[: self.s.max_spec_chars],
                spec.get("inputs"),
                owner=is_owner_task(env),  # from the hub-stamped envelope, never the task text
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
        self._spent.append(
            (
                self.clock(),
                outcome.cost_usd if outcome.cost_usd is not None else self.s.max_budget_usd,
            )
        )  # an unknown cost counts as the cap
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

    async def release_stale(self) -> int:
        """After a crash/kill a claimed task would stay `working` forever: fail what we still hold.
        A hub without GET /v1/tasks?claimed_by=me is tolerated (logged, nothing released)."""
        try:
            held = await self.hub.my_working_tasks()
        except HubError as e:
            log.warning("cannot list held tasks", extra={"status": e.status})
            return 0
        n = 0
        for t in held:
            try:
                await self.hub.update(
                    str(t["message_id"]), "failed", "worker restarted", "worker restarted"
                )
                n += 1
            except HubError as e:
                log.warning(
                    "release failed", extra={"task_id": t.get("message_id"), "status": e.status}
                )
        if n:
            log.info("released stale tasks", extra={"count": n})
        return n

    async def run(self) -> None:
        """Process the unread backlog first (tasks that arrived while we were down), then
        long-poll with a cursor. The read cursor is advanced after each batch so a restart does not
        redo finished work; claiming is atomic so a duplicate is harmless anyway."""
        cursor: int | None = None
        delay = 1.0
        await self.release_stale()
        while True:
            try:
                res = await self.hub.inbox(cursor, self.s.wait_s)
                delay = 1.0
                msgs = [m for m in res.get("messages", []) if isinstance(m, dict) and "id" in m]
                deferred_at: int | None = None
                for env in msgs:
                    if await self.handle(env) == "rate_limited":
                        deferred_at = int(env.get("seq", 0))  # not claimed, NOT consumed
                        break
                if res.get("next_since") is not None:
                    cursor = max(cursor or 0, int(res["next_since"]))
                    if deferred_at is not None:
                        cursor = max(0, deferred_at - 1)
                    if msgs and cursor:
                        try:
                            await self.hub.mark_read(cursor)
                        except HubError:
                            pass
                if deferred_at is not None:
                    await self.sleep(30.0)  # retry once the hourly/daily budget has room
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

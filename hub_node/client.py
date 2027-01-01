"""The hub connection: authenticated WebSocket, reconnect with backoff, wake requests in,
wake results out.

Protocol (JSON text frames over GET /v1/ws, Authorization: Bearer <launcher token>):
  hub -> node   {"event": "hello", "data": {...}}                       connection established
  hub -> node   {"event": "wake_request", "data": {id, action, target, count?, room?}}
  node -> hub   {"type": "heartbeat"}                                    every 30 s
  node -> hub   {"type": "wake_result", "id": <wake id>, "ok": bool, "error": <short code>?}
Everything else from the hub is ignored. Logs carry wake ids, action names and short codes only.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from websockets.asyncio.client import connect

from hub.auth.secretfile import SecretFileError, read_secret_file
from hub_node import actions, codex
from hub_node.actions import Binaries, Plan, Rejected
from hub_node.config import Settings, TokenError
from hub_node.runner import Runner
from hub_node.session import SessionResolver
from hub_teams import typeonce
from ops import beats

log = logging.getLogger("hub_node")

BACKOFF_START_S = 1.0
BACKOFF_CAP_S = 30.0
SEEN_MAX = 500
NOT_LOGGED_IN = (
    b"not logged in"  # claude -p prints this when it finds no login (matched only, never stored)
)
MAX_FRAME_BYTES = 64 * 1024
TEAM_LAUNCH_TIMEOUT_S = (
    900.0  # provisioning starts N claude sessions and answers their first-run dialogs
)

TokenSource = Callable[[], str | None]


def _text(out: bytes | str) -> str:
    return out.decode(errors="replace") if isinstance(out, bytes) else out


class HubNode:
    def __init__(
        self,
        settings: Settings,
        token_source: TokenSource,
        runner: Runner,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        connect_fn: Callable[..., Any] = connect,
        resolver: Any = None,
    ) -> None:
        self.s, self._token_source, self.runner = settings, token_source, runner
        self._sleep, self._clock, self._connect = sleep, clock, connect_fn
        self.bins: Binaries = settings.binaries
        self.resolver = resolver or SessionResolver(settings)
        self._inflight = 0
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._last_run: dict[str, float] = {}
        self._slots = asyncio.Semaphore(settings.max_concurrent)
        self._codex_poke = codex.poke
        self._tasks: set[asyncio.Task[None]] = set()
        self.connects = 0

    # ---- one wake ---------------------------------------------------------------------------
    async def execute(self, request: Any) -> dict[str, Any]:
        """Validate and run one wake request. Returns the wake_result frame. Never raises."""
        wake_id = request.get("id") if isinstance(request, dict) else None
        wid = wake_id if isinstance(wake_id, str) else ""
        try:
            plan = actions.plan(request, self.bins, self.resolver)
        except Rejected as r:
            log.warning("wake rejected", extra={"wake_id": wid[:26], "error": r.code})
            return {"type": "wake_result", "id": wid, "ok": False, "error": r.code}
        if plan.wake_id in self._seen:
            return {"type": "wake_result", "id": plan.wake_id, "ok": True, "error": "duplicate"}
        if self._inflight >= self.s.max_pending:
            return {"type": "wake_result", "id": plan.wake_id, "ok": False, "error": "busy"}
        interval = (
            0.0
            if plan.action
            == actions.TEAM_LAUNCH  # one run id = one launch; the claim on the hub makes a repeat harmless
            else self.s.min_resume_interval_s
            if plan.action == "resume"
            else self.s.min_tmux_interval_s
        )
        now = self._clock()
        last = self._last_run.get(plan.key)
        if last is not None and now - last < interval:  # not remembered: the hub may retry the id
            return {"type": "wake_result", "id": plan.wake_id, "ok": False, "error": "too_soon"}
        self._remember(plan.wake_id)  # only now that the wake is accepted
        self._last_run[plan.key] = now
        self._prune(now)
        self._inflight += 1
        try:
            async with self._slots:
                ok, code = await self._run(plan)
        finally:
            self._inflight -= 1
        log.info(
            "wake done",
            extra={"wake_id": plan.wake_id, "action": plan.action, "ok": ok, "error": code},
        )
        out: dict[str, Any] = {"type": "wake_result", "id": plan.wake_id, "ok": ok}
        if code:
            out["error"] = code
        return out

    def _prune(self, now: float) -> None:
        if len(self._last_run) > 1000:
            horizon = now - 3600
            self._last_run = {k: t for k, t in self._last_run.items() if t > horizon}

    async def _codex(self, plan: Plan) -> tuple[bool, str | None]:
        """The app-server first. Only when NOTHING answers there does the tmux doorbell take over: a server that answered
        "it is waiting on its user" must never be followed by typing into that prompt."""
        assert plan.codex is not None
        token = ""
        if self.s.codex_token_file:
            try:
                token = read_secret_file(self.s.codex_token_file)
            except SecretFileError:
                return False, "codex_token_unreadable"
        code = await self._codex_poke(plan.codex[0], plan.codex[1], token, self.s.codex_timeout_s)
        if code == codex.UNREACHABLE and plan.precheck_pane is not None:
            ok, fallback = await self._run(replace(plan, action="tmux", codex=None))
            return ok, None if ok else fallback
        return code is None, code

    async def _run(self, plan: Plan) -> tuple[bool, str | None]:
        if plan.codex is not None:
            return await self._codex(plan)
        try:
            if plan.precheck_pane is not None and not await self._pane_exists(
                plan.precheck_pane, plan.socket
            ):
                return False, "pane_not_found"
            if plan.action == "tmux" and plan.precheck_pane is not None:
                return await self._type_wake(plan.precheck_pane, plan.socket)
            limit = (
                TEAM_LAUNCH_TIMEOUT_S
                if plan.action == actions.TEAM_LAUNCH
                else self.s.action_timeout_s
                if plan.action == "resume"
                else self.s.tmux_timeout_s
            )
            for cmd in plan.commands:
                debug = plan.action == "resume" and bool(self.s.debug_output_file)
                res = await self.runner.run(
                    cmd,
                    timeout_s=limit,
                    scan=NOT_LOGGED_IN if plan.action == "resume" else None,
                    capture=debug,
                )
                if res.timed_out:
                    return False, "timeout"
                if res.returncode != 0:
                    if debug:
                        self._keep_failed_output(plan.wake_id, res.returncode, res.stdout)
                    if res.matched:  # claude said it has no login: a clear code instead of exit_1
                        return False, "claude_not_logged_in"
                    return False, f"exit_{res.returncode}"
        except FileNotFoundError:
            return False, "binary_missing"
        except OSError:
            return False, "os_error"
        return True, None

    async def _type_wake(self, pane: str, socket: str | None) -> tuple[bool, str | None]:
        """The one way in (hub_teams.typeonce): look, then one guarded command. `pane_*` answers are tried again by the hub."""
        looked_at = time.time()  # before the look: a key during it refuses the send
        res = await self.runner.run(
            actions.capture_pane_command(pane, self.bins, socket),
            timeout_s=self.s.tmux_timeout_s,
            capture=True,
        )
        if res.timed_out or res.returncode != 0:
            return False, "pane_unreadable"
        if why := typeonce.why_not(_text(res.stdout)):
            return False, f"pane_{why}"
        res = await self.runner.run(
            actions.type_command(pane, self.bins, looked_at, socket),
            timeout_s=self.s.tmux_timeout_s,
            capture=True,
        )
        if res.timed_out:
            return False, "timeout"
        if res.returncode != 0:
            return False, f"exit_{res.returncode}"
        sent = _text(res.stdout).strip() == typeonce.SENT
        return (True, None) if sent else (False, "pane_person_typing")

    def _keep_failed_output(self, wake_id: str, code: int | None, out: bytes) -> None:
        """Opt-in diagnosis (HUB_NODE_DEBUG_OUTPUT_FILE, off by default): the last 8 KB of a FAILED resume's output in a
        0600 file (replaced each time, never a symlink). It can contain the resumed session's text: keep it private and
        delete it afterwards. Nothing from it reaches the log or the hub."""
        try:
            fd = os.open(
                self.s.debug_output_file,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(fd, "wb") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(f"wake {wake_id} exit {code}\n".encode() + out[-8192:])
        except OSError:
            log.warning("could not write the debug output file")

    async def _pane_exists(self, pane: str, socket: str | None = None) -> bool:
        res = await self.runner.run(
            actions.list_panes_command(self.bins, socket), timeout_s=10.0, capture=True
        )
        if res.returncode != 0:
            return False
        for line in res.stdout.decode(errors="replace").splitlines():
            ident, _, name = line.partition(" ")
            if pane in (ident, name):
                return True
        return False

    def _remember(self, wake_id: str) -> None:
        self._seen[wake_id] = None
        while len(self._seen) > SEEN_MAX:
            self._seen.popitem(last=False)

    # ---- the connection ---------------------------------------------------------------------
    async def _serve(self, ws: Any) -> None:
        async def beat() -> None:
            while True:
                await asyncio.sleep(self.s.heartbeat_s)  # real time: not the backoff sleeper
                await ws.send(json.dumps({"type": "heartbeat"}))
                beats.beat("hub-node", "link")  # a frame went out

        async def answer(request: Any) -> None:
            result = await self.execute(request)
            with contextlib.suppress(Exception):  # connection may be gone; the hub times out
                await ws.send(json.dumps(result))

        beater = asyncio.create_task(beat())
        try:
            async for raw in ws:
                if isinstance(raw, bytes) or len(raw) > MAX_FRAME_BYTES:
                    continue
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(frame, dict) and frame.get("event") == "wake_request":
                    t = asyncio.create_task(answer(frame.get("data")))
                    self._tasks.add(t)
                    t.add_done_callback(self._tasks.discard)
        finally:
            beater.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await beater

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        delay = BACKOFF_START_S
        while stop is None or not stop.is_set():
            beats.beat(
                "hub-node", "link"
            )  # the last try to connect has ended: a hub that is away is not this program's fault
            try:
                token = self._token_source()
            except TokenError as e:
                log.error("token unusable", extra={"error": type(e).__name__})
                await self._sleep(delay)
                delay = min(delay * 2, BACKOFF_CAP_S)
                continue
            if not token:
                log.warning("no launcher token yet (Keychain item or HUB_NODE_TOKEN_FILE)")
                await self._sleep(delay)
                delay = min(delay * 2, BACKOFF_CAP_S)
                continue
            connected_at: float | None = None
            try:
                async with self._connect(
                    self.s.ws_url,
                    additional_headers={"Authorization": f"Bearer {token}"},
                    max_size=MAX_FRAME_BYTES,
                    open_timeout=10,
                ) as ws:
                    self.connects += 1
                    connected_at = self._clock()
                    log.info("connected", extra={"machine": self.s.machine})
                    await self._serve(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # hub down, token rejected (401/403), protocol error
                log.warning("hub connection lost", extra={"error": type(e).__name__})
            if connected_at is not None and self._clock() - connected_at > 60:
                delay = BACKOFF_START_S  # it was a healthy session: start over
            if stop is not None and stop.is_set():
                return
            await self._sleep(delay)
            delay = min(delay * 2, BACKOFF_CAP_S)

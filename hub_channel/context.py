"""Self-report of this Claude Code session's context-window use (TASK-194).

hub_channel runs inside every Claude Code agent's session. It reads ITS OWN session transcript (the tail only), works out tokens over the
model's real window with the ONE shared table (hub_teams.policies.window_for) and sends the number to the hub (`PUT /v1/agents/me/context`,
identity from the token). Unknown stays unknown: no transcript yet, no usage yet, or a model whose window is not in the table all send
`ctx_pct: null` with a short reason, never 0 and never a guess. Numbers only: no transcript text ever leaves the machine."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from hub_channel.config import Settings

log = logging.getLogger("hub_channel.context")

TAIL_BYTES = (
    256 * 1024,
    2 * 1024 * 1024,
    16 * 1024 * 1024,
)  # a transcript can be tens of MB: read the end, widen only if no usage is in it
RESEND_S = 60.0  # even an unchanged number is re-sent this often (it is the heartbeat the card's "age" counts from)
SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def current_session_id(settings: Settings) -> str:
    """The session id NOW: the SessionStart hook's per-process record (it follows /clear), else the id Claude Code gave this process."""
    rec = settings.session_dir / f"pid-{settings.claude_pid}.json"
    try:
        sid = str(json.loads(rec.read_text()).get("session_id") or "")
        if SID_RE.match(sid):
            return sid
    except (OSError, ValueError, AttributeError):
        pass
    return settings.session_id if SID_RE.match(settings.session_id or "") else ""


def transcript_path(sid: str, config_dir: Path | None = None) -> Path | None:
    base = (
        config_dir or Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
    ) / "projects"
    try:
        hits = sorted(base.glob(f"*/{sid}.jsonl"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    return hits[-1] if hits else None


def _tail_lines(path: Path, nbytes: int) -> list[str]:
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - nbytes))
        data = f.read()
    lines = data.decode("utf-8", errors="ignore").splitlines()
    return lines[1:] if size > nbytes and lines else lines  # the first line is cut in the middle


def measure(settings: Settings, config_dir: Path | None = None) -> dict[str, Any]:
    """The report for this session right now: {ctx_pct|None, tokens, window, model, reason}."""
    from hub_teams import policies

    sid = current_session_id(settings)
    if not sid:
        return {"ctx_pct": None, "reason": "no session id yet"}
    path = transcript_path(sid, config_dir)
    if path is None:
        return {"ctx_pct": None, "reason": "no transcript yet"}
    tokens, model = 0, ""
    try:
        for n in TAIL_BYTES:
            tokens, model = policies.context_from_lines(_tail_lines(path, n))
            if tokens:
                break
    except OSError:
        return {"ctx_pct": None, "reason": "transcript unreadable"}
    if not tokens:
        return {"ctx_pct": None, "model": model[:80], "reason": "no usage in the transcript yet"}
    win = policies.window_for(model)
    if win is None:
        return {
            "ctx_pct": None,
            "tokens": tokens,
            "model": model[:80],
            "reason": "window of this model is unknown",
        }
    return {
        "ctx_pct": round(min(100.0, 100.0 * tokens / win), 1),
        "tokens": tokens,
        "window": win,
        "model": model[:80],
        "reason": "",
    }


class ContextReporter:
    """Sends the measurement every `interval_s` seconds when it changed, and at least every RESEND_S. Never raises into the server."""

    def __init__(self, link: Any, settings: Settings, interval_s: float | None = None) -> None:
        self.link, self.settings = link, settings
        self.interval_s = settings.ctx_interval_s if interval_s is None else interval_s
        self._last: dict[str, Any] | None = None
        self._last_at = 0.0

    async def tick(self, now: float) -> bool:
        body = await asyncio.to_thread(measure, self.settings)
        if body == self._last and now - self._last_at < RESEND_S:
            return False
        await self.link.put_context(body)
        self._last, self._last_at = body, now
        return True

    async def run(self) -> None:
        if self.interval_s <= 0:
            return
        loop = asyncio.get_running_loop()
        while True:
            try:
                await self.tick(loop.time())
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the hub is down, the token is not there yet, hub_teams is missing: try again later
                log.info("context report skipped", extra={"error": type(e).__name__})
            await asyncio.sleep(self.interval_s)

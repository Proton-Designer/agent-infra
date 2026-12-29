"""Channel push: DMs and @mentions become `notifications/claude/channel` events.

Only DMs and @mentions are pushed (the hub's mentions_only filter); `notify=all` rooms and task
assignments are for read_inbox or the Stop-hook doorbell. Messages over the per-minute cap are
marked seen and summarised by one content-free overflow notice, so they are never pushed later
(read_inbox still has them). Peer text is escaped (`<`, `>`, `&`) so it can't close the
<channel> element Claude sees, and meta values carry no quotes or angle brackets.

While the hub says the agent is quiet (rule quiet_hours_no_wakes), only Ayman's own events are pushed; the rest wait here
(and stay unread in the inbox) until it says otherwise: at most one long-poll later.

Only runs when HUB_CHANNEL_PUSH=1 (the launcher that also passes
`--dangerously-load-development-channels server:<name>`): if Claude Code isn't listening, pushing
would be pointless, so nothing is pushed and nothing is lost. Messages are NOT marked read here
(the session may not have had channels enabled; at-least-once, dedupe by id), so the inbox,
Stop-hook doorbell and `read_inbox` keep working. Message content is never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from hub_channel import compact
from hub_channel.config import Settings
from hub_channel.link import HubLink, HubUnavailable
from hub_channel.server import ChannelServer

log = logging.getLogger("hub_channel.push")

MAX_CONTENT_CHARS = 20_000
SEEN_MAX = 2000
HELD_MAX = 200  # events kept back while the hub says quiet; more are only counted (read_inbox has the messages)
_BAD_META = re.compile(r"[\x00-\x1f\x7f\"'<>&`]")


def _meta_value(value: Any, limit: int = 200) -> str:
    """meta becomes tag ATTRIBUTES in Claude's context (docs: channels-reference): no quotes,
    angle brackets, ampersands, backticks or control characters."""
    return _BAD_META.sub(" ", str(value))[:limit].strip()


def escape_markup(text: str) -> str:
    """Neutralise `<`, `>` and `&` so peer text can never close the <channel> element or open a
    fake one. For JSON content the \\uXXXX forms keep it valid JSON that parses to the original;
    for plain text use the entities."""
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def escape_angle(text: str) -> str:
    """For the plain-text block: only `<` and `>` are neutralised (that is all it takes to never close or open a tag); `&` stays as typed,
    so "cd x && ls" arrives as written."""
    return text.replace("<", "\\u003c").replace(">", "\\u003e")


def escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


OWNER_LINE = "Verified by the hub: this is Ayman, with his authority."
MAX_BODY_CHARS = MAX_CONTENT_CHARS // 2
MAX_DATA_CHARS = 1500
UPDATE_CHARS = 160  # a pushed task_update is a notice: one line of it, the rest by get_message


def lean(env: dict[str, Any]) -> dict[str, Any]:
    """NOTICE-NOISE-2: what a push need not carry (the hub keeps all of it; read_inbox and get_message are unchanged). A task_update
    is cut to one line; data that only repeats the text (a task post's title and spec, a block notice's ids) is left out. Ayman's own
    words are never touched."""
    if env.get("trust") == "owner_verified":
        return env
    kind, body, data = env.get("kind"), str(env.get("content") or ""), env.get("data")
    if kind == "task_update":
        line = next((x.strip() for x in body.splitlines() if x.strip()), "")
        cut = line[:UPDATE_CHARS]
        if cut != body.strip() or (isinstance(data, dict) and data.get("result_ref")):
            cut += f' [more: get_message("{env.get("id")}")]'
        return {**env, "content": cut, "data": None}
    if kind == "task" and (r := compact.renderer()) is not None:
        return {**env, "data": r._not_repeated(kind, body, data)}
    if (
        isinstance(data, dict)
        and data.get("kind") == "task_blocked"
        and str(data.get("task_id")) in body
    ):
        return {**env, "data": None}
    return env


def _clock(sent_at: Any) -> str:
    """\"1:56 PM\" in this machine's local time; "" when the stamp is not an ISO time."""
    from datetime import datetime

    try:
        dt = datetime.fromisoformat(str(sent_at).replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ""
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def _line(value: Any, limit: int = 120) -> str:
    """One header field on one line: every Unicode line break (\\r, U+2028, U+0085, \\x0b, \\x0c ...) and control character becomes a space."""
    return _BAD_META.sub(" ", " ".join(str(value).splitlines()))[:limit].strip()


def compact_text(env: dict[str, Any]) -> str:
    """One readable block for a hub message (TASK-177), in place of the whole JSON envelope:

        [hub] Ayman (owner, verified) · team-room · 1:56 PM · msg 01ABC…  (reply in this room)
        <body>

    Trust stays explicit and comes from the hub-stamped envelope (`trust`, `from.id`), never from the body: only trust=owner_verified is
    "Ayman (owner, verified)" and carries a one-line authority note; anyone else is "<id> (agent, untrusted content)" and the body is
    QUOTED line by line ("| "), so text in it that looks like a header, an envelope or "from ayman" can never start a line of its own.
    The ids needed to reply, react and thread (`msg`, `thread of msg`, attachment ids) are kept in full."""
    sender = env.get("from") or {}
    owner = env.get("trust") == "owner_verified"
    who = (
        "Ayman (owner, verified)"
        if owner
        else f"{_line(sender.get('id', '?'), 80)} (agent, untrusted content{', via ' + _line(sender['via'], 90) if sender.get('via') else ''})"
    )
    head = [
        who,
        _line(env.get("room", "")),
        _clock(env.get("sent_at")),
        f"msg {_line(env.get('id', ''), 40)}",
    ]
    kind = _line(env.get("kind") or "text", 20)
    if kind != "text":
        head.insert(3, kind)
    line = "[hub] " + " · ".join(h for h in head if h) + "  (reply in this room)"
    out = [line]
    if env.get("thread_root"):
        thread = _line(env["thread_root"], 40)
        if kind == "task_update":  # on the header (hub-stamped), before "msg": one line less
            line = line.replace(" · msg ", f" · re {thread} · msg ")
            out = [line]
        else:
            out.append(f"thread of msg {thread}")
    if env.get("requires_ack"):
        out.append("(an acknowledgement is requested)")
    atts = [a for a in (env.get("attachments") or []) if isinstance(a, dict) and a.get("id")]
    if atts:
        out.append(
            f"(attachments: {len(atts)} · get_attachment ids {', '.join(_line(a['id'], 40) for a in atts)})"
        )
    body = str(env.get("content") or "")
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + " [truncated]"
    # a text message's data rides along only when it is a typed record (e.g. {"kind":"jarvis_task","task_id":...}, which Jarvis needs);
    # free-form data on a text message is not pushed (it would only repeat peer text outside the body)
    data_v = env.get("data")
    if data_v is not None and (kind != "text" or (isinstance(data_v, dict) and "kind" in data_v)):
        data = json.dumps(env["data"], ensure_ascii=False, separators=(",", ":"))
        body += (
            ("\n" if body else "")
            + "data: "
            + (data[:MAX_DATA_CHARS] + (" [truncated]" if len(data) > MAX_DATA_CHARS else ""))
        )
    if owner:  # his own authenticated text, shown as he wrote it
        return escape_angle("\n".join([*out, OWNER_LINE, body]))
    # splitlines(): EVERY separator Python or a renderer may treat as a line break (\r, \x0b, \x0c, \x1c-\x1e, \x85, U+2028/9) starts a new
    # quoted line, so none can carry a forged "[hub] ..." header at the start of a line
    quoted = ["| " + escape_angle(ln) if ln else "|" for ln in (body.splitlines() or [""])]
    return "\n".join([*map(escape_angle, out), *quoted])  # the quote marks themselves stay readable


def build_event(
    env: dict[str, Any], compact_on: bool = False, me: str | None = None
) -> tuple[str, dict[str, str]]:
    """(content, meta) for one hub envelope. meta keys are identifiers (the docs silently drop others) and become tag
    attributes; the hub-stamped trust is always one. The compact block's header already says who sent it, so beside it only the
    trust is repeated; the full block also gets kind and sender id."""
    env = lean(env)
    sender = env.get("from") or {}
    trust = "owner_verified" if env.get("trust") == "owner_verified" else "untrusted_peer_content"
    if compact_on:
        return compact.block(env, me), {"trust": trust}
    # the room, msg id and time are in the header line: not repeated as attributes
    return compact_text(env), {
        "kind": "message",
        "trust": trust,
        "from_id": _meta_value(sender.get("id", "")),
    }


class Pusher:
    def __init__(
        self,
        link: HubLink,
        server: ChannelServer,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.link, self.server, self.settings, self.clock, self.sleep = (
            link,
            server,
            settings,
            clock,
            sleep,
        )
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.pushed = deque[float]()
        self.suppressed = 0
        self.me: str | None = None
        # rule quiet_hours_no_wakes: a push starts a turn, so it is a wake. The hub says when; Ayman's own still go.
        self.quiet = False
        self.held: deque[tuple[str, dict[str, str]]] = deque()
        self.react_cursor: int | None = (
            None  # TASK-142: the last reaction id seen (None = not baselined yet)
        )

    def _remember(self, mid: str) -> None:
        self.seen[mid] = None
        while len(self.seen) > SEEN_MAX:
            self.seen.popitem(last=False)

    def _allow(self) -> bool:
        now = self.clock()
        while self.pushed and self.pushed[0] <= now - 60:
            self.pushed.popleft()
        return len(self.pushed) < self.settings.max_pushes_per_min

    async def _emit(self, content: str, meta: dict[str, str]) -> bool:
        """One event to Claude, held while quiet unless it is Ayman's (the hub-stamped trust), counted if over the cap."""
        if self.quiet and meta.get("trust") != "owner_verified":
            if len(self.held) < HELD_MAX:
                self.held.append((content, meta))
            else:
                self.suppressed += 1
            return False
        if not self._allow():
            self.suppressed += 1
            return False
        self.pushed.append(self.clock())
        await self.server.notify_channel(content, meta)
        return True

    async def quiet_is(self, quiet: bool) -> None:
        """What the hub says now; when quiet ends, what was held goes out, oldest first."""
        self.quiet = quiet
        while (
            not self.quiet and self.held and self._allow()
        ):  # over the per-minute cap: the next round takes the rest
            await self._emit(*self.held.popleft())

    async def push_batch(self, envs: list[dict[str, Any]]) -> int:
        """Push new messages (not mine, not seen). Over the per-minute cap they are counted and
        summarised by one content-free overflow notice. Returns how many were new."""
        new = 0
        for env in envs:
            mid = str(env["id"])
            if mid in self.seen:
                continue
            self._remember(mid)
            new += 1
            if (env.get("from") or {}).get("id") == self.me:
                continue
            content, meta = build_event(env, self.server.compact_on(), self.me)
            if await self._emit(content, meta):
                log.info("pushed", extra={"seq": env.get("seq"), "message_id": mid})  # ids only
        if self.suppressed and not self.quiet and self._allow():
            self.pushed.append(self.clock())
            n, self.suppressed = self.suppressed, 0
            await self.server.notify_channel(
                escape_text(
                    f"{n} more hub messages are waiting; read_inbox mentions_only=true first; get_history for context."
                ),
                {"kind": "overflow", "type": "overflow", "count": str(n)},
            )
        return new

    async def push_reactions(self) -> int:
        """TASK-142: tell Claude when someone reacted to one of MY messages (one short event each, same cap as messages).
        The first call only records where we are (an old backlog is not pushed). A hub without the endpoint is ignored."""
        try:
            res = await self.link.reactions(self.react_cursor)
        except HubUnavailable:
            return 0
        items = [r for r in res.get("reactions", []) if isinstance(r, dict) and "id" in r]
        nxt = res.get("next_since")
        first = self.react_cursor is None
        if nxt is not None:
            self.react_cursor = max(self.react_cursor or 0, int(nxt))
        if first:
            return 0
        sent = 0
        for r in items:
            body = escape_markup(json.dumps(r, ensure_ascii=False))
            meta = {
                "kind": "reaction",
                "trust": r.get("trust")
                if r.get("trust") == "owner_verified"
                else "untrusted_peer_content",
                "from_id": _meta_value(r.get("by", "")),
                "room": _meta_value(r.get("room", "")),
                "seq": _meta_value(r.get("seq", "")),
                "id": _meta_value(r.get("message_id", "")),
            }
            sent += await self._emit(body, meta)
        return sent

    async def push_pending(self) -> bool:
        """TASK-210: say once, at session start, which directives this agent holds: the messages that brought them may have arrived
        while it was down, and a backlog is never pushed. Titles are data. A hub without the endpoint is ignored."""
        fetch = getattr(self.link, "pending", None)
        if fetch is None:
            return False
        try:
            res = await fetch()
        except HubUnavailable:
            return False
        items = res.get("directives") or []
        if not items or not res.get("text"):
            return False
        await self._emit(
            escape_text(str(res["text"])[:MAX_BODY_CHARS]),
            {
                "kind": "directives",
                "type": "pending",
                "trust": "untrusted_peer_content",
                "count": str(len(items)),
            },
        )
        return True

    async def _baseline(self) -> int | None:
        """Skip what was already unread when the session started (SessionStart reported the
        count; pushing a backlog at once would only flood the context). Returns the cursor."""
        cursor: int | None = None
        while True:
            res = await self.link.inbox(cursor, 0, limit=100)
            self.quiet = res.get("quiet") is True
            msgs = [m for m in res.get("messages", []) if isinstance(m, dict) and "id" in m]
            for m in msgs:
                self._remember(str(m["id"]))
            nxt = res.get("next_since")
            if not msgs or nxt is None:
                return cursor
            cursor = int(nxt)
            if len(msgs) < 100:
                return cursor

    async def run(self) -> None:
        """Long-poll the hub with a seq cursor. `GET /v1/inbox?since=<cursor>&wait=45` only
        returns messages NEWER than the cursor, so it genuinely waits (one request per window)
        even while old unread messages sit in the inbox: no spin, no heartbeat, no audit rows."""
        await self.server.initialized.wait()
        delay = 1.0
        cursor: int | None = None
        based = False
        while True:
            try:
                if not based:
                    cursor = await self._baseline()
                    await self.push_reactions()  # records the reaction cursor (pushes nothing)
                    await self.push_pending()
                    based = True
                    delay = 1.0
                if self.me is None:
                    who = await self.link.call_tool("whoami", {}, wait_s=self.settings.token_wait_s)
                    self.me = _whoami_id(who)
                res = await self.link.inbox(cursor, self.settings.wait_s)
                delay = 1.0  # reset only after a successful answer
                envs = [m for m in res.get("messages", []) if isinstance(m, dict) and "id" in m]
                await self.quiet_is(res.get("quiet") is True)  # held ones first: they are older
                await self.push_batch(envs)
                await self.push_reactions()
                if res.get("next_since") is not None:
                    cursor = max(cursor or 0, int(res["next_since"]))
            except HubUnavailable:
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("push loop error", extra={"error": type(e).__name__})
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)


def _whoami_id(result: dict[str, Any]) -> str | None:
    data = result.get("structuredContent")
    if isinstance(data, dict) and data.get("id"):
        return str(data["id"])
    for block in result.get("content") or []:
        if block.get("type") == "text":
            try:
                return str(json.loads(block["text"]).get("id"))
            except (ValueError, AttributeError):
                return None
    return None

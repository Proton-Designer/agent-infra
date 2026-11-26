"""W2-3 (Comms v2 §5.4): wake a Codex session through its own app-server instead of typing into tmux. The reply to the request is
a real acknowledgement.

Protocol: https://developers.openai.com/codex/app-server (checked 2026-11-26): JSON-RPC without the "jsonrpc" header, one
message per WebSocket text frame; `initialize` + `initialized`; `thread/loaded/list`, `thread/read` (status), `thread/turns/list`;
`turn/steer` (needs `expectedTurnId`) while a turn runs, `turn/start` when the thread is idle.

Loopback only: the host is a constant here, never from the hub; the hub names a port. The text is the same fixed line the tmux
doorbell types (a wake carries no content, ADR 0008). Nothing the server sends is stored or logged, and its requests to the
client (approvals) are never answered: this client only ever wakes."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from hub_node.actions import TMUX_TEXT

HOST = "127.0.0.1"
TIMEOUT_S = 10.0
MAX_FRAME = 4 * 1024 * 1024
UNREACHABLE = "codex_unreachable"  # refused or timed out before any answer: the one outcome tmux may take over from
AUTH_REJECTED = "codex_auth_rejected"  # a server IS there and refused the token: the hub tells Ayman; nothing is typed


class _Rpc(Exception):
    pass


async def _call(ws: Any, ident: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
    await ws.send(json.dumps({"method": method, "id": ident, "params": params}))
    while True:
        msg = json.loads(await ws.recv())
        # notifications and the server's own requests carry a method: not our answer
        if isinstance(msg, dict) and msg.get("id") == ident and "method" not in msg:
            if "error" in msg or not isinstance(msg.get("result"), dict):
                raise _Rpc(method)
            return msg["result"]


async def _thread(ws: Any, wanted: str | None) -> str | None:
    if wanted:
        return wanted
    loaded = (await _call(ws, 2, "thread/loaded/list", {})).get("data")
    # more than one open conversation and none named: never guess which one is the agent's
    return loaded[0] if isinstance(loaded, list) and len(loaded) == 1 else None


async def _poke(ws: Any, thread_id: str | None) -> str | None:
    await _call(
        ws,
        1,
        "initialize",
        {"clientInfo": {"name": "agent_hub_node", "title": "Agent Hub node", "version": "1"}},
    )
    await ws.send(json.dumps({"method": "initialized", "params": {}}))
    thread = await _thread(ws, thread_id)
    if not isinstance(thread, str):
        return "codex_no_thread"
    status = (await _call(ws, 3, "thread/read", {"threadId": thread})).get("thread", {}).get(
        "status"
    ) or {}
    kind = status.get("type")
    if kind == "notLoaded":
        return "codex_not_loaded"  # nobody has that conversation open: waking it would start work nobody sees
    if kind not in ("idle", "active"):
        return "codex_bad_state"
    # waiting on an approval or on its user: a prompt is showing, leave it alone
    if status.get("activeFlags"):
        return "codex_waiting_on_user"
    said = [{"type": "text", "text": TMUX_TEXT}]
    if kind == "active":
        turns = (
            await _call(
                ws,
                4,
                "thread/turns/list",
                {"threadId": thread, "limit": 1, "sortDirection": "desc"},
            )
        ).get("data")
        turn = turns[0] if isinstance(turns, list) and turns else {}
        if turn.get("status") == "inProgress":
            try:
                await _call(
                    ws,
                    5,
                    "turn/steer",
                    {"threadId": thread, "input": said, "expectedTurnId": turn.get("id")},
                )
                return None
            except _Rpc:
                pass  # the turn ended between the two calls: start the next one
    await _call(ws, 6, "turn/start", {"threadId": thread, "input": said})
    return None


async def poke(
    port: int, thread_id: str | None, token: str = "", timeout_s: float = TIMEOUT_S
) -> str | None:
    """None = the app-server acknowledged the turn. Otherwise a short error code; never raises, never logs what was said."""
    headers = {"Authorization": f"Bearer {token}"} if token else None
    connected = False
    try:
        async with asyncio.timeout(timeout_s):
            async with connect(
                f"ws://{HOST}:{port}",
                additional_headers=headers,
                proxy=None,
                max_size=MAX_FRAME,
                open_timeout=timeout_s,
            ) as ws:
                connected = True
                return await _poke(ws, thread_id)
    except _Rpc:
        return "codex_rpc_error"
    except InvalidStatus as e:  # it answered the handshake with an HTTP refusal
        return AUTH_REJECTED if e.response.status_code in (401, 403) else "codex_handshake_rejected"
    except (ConnectionRefusedError, TimeoutError):
        # before the handshake = no server answers there; after it = a server that stopped talking
        return "codex_protocol_error" if connected else UNREACHABLE
    except (OSError, WebSocketException, ValueError, AttributeError, TypeError):
        return "codex_protocol_error"  # something answered and made no sense: never type into whatever it is

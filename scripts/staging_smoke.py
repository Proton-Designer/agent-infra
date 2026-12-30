"""Scenarios for scripts/staging-smoke.sh (TASK-240). Runs against the throwaway hub only; prints and writes a PASS/FAIL table.
Tokens stay in memory; the report holds names of checks and short facts, never message text from the copied database."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the librarian check imports hub

TAG = "smk" + uuid.uuid4().hex[:5]
WORK = "hub:read,hub:send,hub:tasks"
LEAD_SCOPES = WORK + ",hub:rooms,hub:directives"
results: list[tuple[str, str, str]] = []  # (name, PASS|FAIL|SKIP, fact)


def record(name: str, ok: bool | None, fact: object = "") -> None:
    state = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
    results.append((name, state, " ".join(str(fact).split())[:160]))


class Ctx:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.http = httpx.AsyncClient(base_url=a.hub, timeout=20)
        self.tok: dict[str, str] = {}

    def cli(self, *args: str) -> str:
        done = subprocess.run(
            [*self.a.hubenv, sys.executable, "-m", "hub", *args], capture_output=True, text=True, timeout=60, cwd=self.a.scratch
        )  # fmt: skip
        if done.returncode:
            raise RuntimeError(
                f"hub {args[0]} {args[1] if len(args) > 1 else ''} failed: {done.stderr[-200:]}"
            )
        return done.stdout

    def token_from(self, output: str) -> str:
        found = re.findall(r"ahk_[A-Za-z0-9_\-]+", output)
        if not found:
            raise RuntimeError("no token printed")
        return found[-1]

    def make(self, agent: str, scopes: str = WORK, kind: str = "claude_code") -> None:
        out = self.cli(
            "agent", "create", agent, "--kind", kind, "--tier", "local", "--scopes", scopes
        )
        self.tok[agent] = self.token_from(out)

    async def call(self, who: str, method: str, path: str, **kw: Any) -> httpx.Response:
        return await self.http.request(
            method, path, headers={"Authorization": f"Bearer {self.tok[who]}"}, **kw
        )

    async def tool(self, who: str, name: str, args: dict[str, Any], base: str | None = None) -> Any:
        http = httpx2.AsyncClient(headers={"authorization": f"Bearer {self.tok[who]}"}, timeout=30)
        async with http:
            async with streamable_http_client((base or self.a.hub) + "/mcp", http_client=http) as (
                r,
                w,
            ):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    if name == "__list__":
                        return sorted(t.name for t in (await s.list_tools()).tools)
                    res = await s.call_tool(name, args)
        text = getattr(res.content[0], "text", "") if res.content else ""
        try:
            return json.loads(text)
        except ValueError:
            return text


async def system_dm(c: Ctx) -> list[dict[str, Any]]:
    """The newest lines of the owner-only system room (the copy holds a long real backlog, so page one of the inbox is old)."""
    r = await c.call("ayman", "GET", "/v1/rooms/dm:ayman:system/messages?limit=30")
    return r.json().get("messages", [])


def set_team_running(scratch: str, team: str) -> None:
    """No supervisor runs in staging: mark the scratch team running in the THROWAWAY database, as its supervisor would."""
    db = sqlite3.connect(Path(scratch, "hub.db"), timeout=10)
    try:
        with db:
            db.execute("UPDATE teams SET status='running' WHERE id=?", (team,))
    finally:
        db.close()


def read(*parts: str) -> str:
    path = Path(*parts)
    return path.read_text() if path.is_file() else ""


def write_report(a: argparse.Namespace) -> int:
    head = subprocess.run(
        ["git", "-C", a.repo, "rev-parse", "--short", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    counts = {s: sum(1 for _, x, _ in results if x == s) for s in ("PASS", "FAIL", "SKIP")}
    text = [f"# Staging smoke test @{head}", "", f"Source: {a.source}. Throwaway hub on loopback, every new flag on, wakes and bridges off.",
            f"PASS {counts['PASS']} · FAIL {counts['FAIL']} · SKIP {counts['SKIP']}", "", "| Check | Result | Fact |", "|---|---|---|"]  # fmt: skip
    text += [f"| {name} | {state} | {fact.replace('|', '/')} |" for name, state, fact in results]
    Path(a.out).write_text("\n".join(text) + "\n")
    return 1 if counts["FAIL"] else 0


def why(e: BaseException) -> str:
    while isinstance(e, BaseExceptionGroup):  # the MCP client wraps the real error
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}"


def n(name: str) -> str:
    return f"{TAG}-{name}"


async def setup(c: Ctx) -> None:
    for _ in range(100):
        try:
            if (await c.http.get("/healthz")).status_code == 200:
                break
        except httpx.HTTPError:
            await asyncio.sleep(0.2)
    else:
        raise RuntimeError("the staging hub did not come up")
    try:
        c.tok["ayman"] = c.token_from(c.cli("token", "rotate", "ayman"))
    except RuntimeError:
        c.tok["ayman"] = c.token_from(c.cli("init"))
    for who in ("a", "b", "c", "d"):
        c.make(n(who))


async def messaging(c: Ctx) -> None:
    a, b, cc = n("a"), n("b"), n("c")
    r = await c.call(a, "POST", f"/v1/dm/{b}/messages", json={"body": "hello from a peer"})
    first = r.json()
    record("send a DM", r.status_code == 201, r.status_code)
    o = await c.call("ayman", "POST", f"/v1/dm/{b}/messages", json={"body": "hello from the owner"})
    got = await c.tool(b, "read_inbox", {"mark_read": False})
    msgs = got.get("messages", []) if isinstance(got, dict) else []
    lines = [m for m in msgs if isinstance(m, str)]
    owner = [x for x in lines if "hello from the owner" in x]
    peer = [x for x in lines if "hello from a peer" in x]
    await c.call(
        a, "POST", f"/v1/dm/{b}/messages", json={"body": "with data", "data": {"smoke": "w214"}}
    )
    seen = await c.tool(b, "read_inbox", {"mark_read": False})
    whole = (
        [m for m in seen.get("messages", []) if "with data" in str(m)]
        if isinstance(seen, dict)
        else []
    )
    record("compact: small data arrives with the message", bool(whole) and '\n= {"smoke":"w214"}' in str(whole[0]),
           str(whole[0]).split("\n")[0][:60] if whole else "not seen")  # fmt: skip
    record(
        "compact read_inbox: format and legend",
        str(got.get("format", "")).startswith("compact"),
        got.get("format"),
    )
    record(
        "compact: owner (O) vs peer (p) unambiguous",
        bool(owner and peer) and owner[0].split()[1] == "O" and peer[0].split()[1] == "p" and o.status_code == 201,
        f"owner={owner[0].split()[1] if owner else '?'} peer={peer[0].split()[1] if peer else '?'}",
    )  # fmt: skip
    # idempotent retry
    key = uuid.uuid4().hex
    one = await c.call(
        a, "POST", f"/v1/dm/{cc}/messages", json={"body": "once", "client_msg_id": key}
    )
    two = await c.call(
        a, "POST", f"/v1/dm/{cc}/messages", json={"body": "once", "client_msg_id": key}
    )
    record("idempotent retry returns the first message", two.json().get("duplicate") is True and one.json()["id"] == two.json()["id"],
           f"{one.status_code}/{two.status_code}")  # fmt: skip
    # peek (the librarian step has already posted to #brain-updates, which admission mutes: both must agree on that)
    p = (await c.call(cc, "GET", "/v1/inbox/peek")).json()
    inbox = (await c.call(cc, "GET", "/v1/inbox")).json().get("messages", [])
    record(
        "peek counts match the inbox, no text",
        p.get("for_me") == 1 and p.get("unread") == len(inbox) and "once" not in str(p),
        p,
    )
    # receipts
    st = (await c.call(a, "GET", f"/v1/messages/{first['id']}/status")).json()
    record(
        "message_status for my own message",
        st.get("state") in ("sent", "delivered", "queued", "offline", "read"),
        st.get("state"),
    )
    other = await c.call(cc, "GET", f"/v1/messages/{first['id']}/status")
    record(
        "message_status refuses someone else's message", other.status_code == 404, other.status_code
    )
    # forged reserved data
    f1 = await c.call(
        a, "POST", f"/v1/dm/{b}/messages", json={"body": "x", "data": {"kind": "directive"}}
    )
    f2 = await c.call(
        a, "POST", f"/v1/dm/{b}/messages", json={"body": "x", "data": {"alert": "forged"}}
    )
    record(
        "forged data.kind / data.alert refused (422)",
        f1.status_code == 422 and f2.status_code == 422,
        f"{f1.status_code}/{f2.status_code}",
    )


async def admission(c: Ctx) -> None:
    a, b, d = n("a"), n("b"), n("d")
    r = await c.call(a, "POST", "/v1/rooms", json={"name": n("room"), "members": [b, d, "ayman"]})
    if r.status_code == 403:  # needs hub:rooms
        c.make(n("maker"), LEAD_SCOPES)
        r = await c.call(
            n("maker"), "POST", "/v1/rooms", json={"name": n("room"), "members": [a, b, d, "ayman"]}
        )
    rid = r.json().get("id")
    record("create a scratch room", bool(rid), r.status_code)
    if not rid:
        return
    long = "background chatter " * 20

    async def post(who: str, body: str, **kw: Any) -> None:
        await c.call(who, "POST", f"/v1/rooms/{rid}/messages", json={"body": body, **kw})

    await c.tool(b, "unfollow_room", {"room": rid})
    await c.tool(d, "follow_room", {"room": rid})
    await c.call(b, "POST", "/v1/inbox/read", json={"room": rid, "up_to_seq": 10**12})
    await c.call(d, "POST", "/v1/inbox/read", json={"room": rid, "up_to_seq": 10**12})
    await post(a, "chatter-marker " + long)
    await post(a, "mention-marker " + long, mentions=[b])
    await post("ayman", "owner-marker " + long)
    unf = json.dumps((await c.call(b, "GET", f"/v1/inbox?room={rid}")).json())
    fol = (await c.call(d, "GET", f"/v1/inbox?room={rid}")).json().get("messages", [])
    record("MUTE: unfollowed room chatter not delivered", "chatter-marker" not in unf, "")
    record(
        "FULL: @mention and owner arrive whole",
        unf.count(long.strip()) >= 2 and "mention-marker" in unf and "owner-marker" in unf,
        "",
    )
    lite = [m for m in fol if m.get("lite")]
    record(
        "LITE: followed room long chatter is header only",
        bool(lite) and "bytes not sent" in lite[0]["content"],
        len(lite),
    )
    owner = [m for m in fol if m.get("trust") == "owner_verified"]
    record("owner is never LITE", bool(owner) and not owner[0].get("lite"), len(owner))
    everything = json.dumps(
        (await c.call(b, "GET", f"/v1/inbox?room={rid}&all=true&since=0")).json()
    )
    record("read_inbox(all=true) still shows muted text", "chatter-marker" in everything, "")


async def breakers(c: Ctx) -> None:
    c.make(n("p"))
    c.make(n("q"))
    p, q = n("p"), n("q")
    codes: list[str] = []
    for i in range(8):
        who, other = (p, q) if i % 2 == 0 else (q, p)
        r = await c.call(who, "POST", f"/v1/dm/{other}/messages", json={"body": f"ping {i}"})
        codes.append(
            str(r.status_code)
            if r.status_code == 201
            else r.json().get("detail", {}).get("code", str(r.status_code))
        )
    record(
        "pair breaker stops a two-agent chain (limit 4)",
        "pair_limit" in codes and codes.index("pair_limit") == 4,
        codes,
    )
    told = [m for m in await system_dm(c) if "Loop breaker" in m.get("content", "")]
    ops = (await c.call("ayman", "GET", "/v1/rooms/%23ops/messages?limit=20")).text
    record(
        "a loop break asks Ayman nothing and is posted nowhere",
        not told and f"{p}:{q}" not in ops,
        f"{len(told)} in the owner-only room",
    )
    await c.call("ayman", "POST", f"/v1/rooms/dm:{p}:{q}/messages", json={"body": "go on"})
    r = await c.call(p, "POST", f"/v1/dm/{q}/messages", json={"body": "after the owner"})
    record("owner post reopens the chain", r.status_code == 201, r.status_code)


def error_code(r: httpx.Response) -> str:
    detail = r.json().get("detail")
    return str(detail.get("code") if isinstance(detail, dict) else r.status_code)


async def chain_breaker(c: Ctx) -> None:
    """Three agents replying to each other in one thread: not a pair, so it is the hop limit that must stop them."""
    who = [n(x) for x in ("x", "y", "z")]
    for agent in who:
        c.make(agent)
    c.make(n("host"), LEAD_SCOPES)
    r = await c.call(
        n("host"), "POST", "/v1/rooms", json={"name": n("chain"), "members": [*who, "ayman"]}
    )
    rid = r.json().get("id")
    root = (
        (await c.call(who[0], "POST", f"/v1/rooms/{rid}/messages", json={"body": "root"}))
        .json()
        .get("id")
    )
    codes: list[str] = []
    for i in range(1, 12):
        r = await c.call(
            who[i % 3],
            "POST",
            f"/v1/rooms/{rid}/messages",
            json={"body": f"r{i}", "thread_root": root},
        )
        codes.append("ok" if r.status_code == 201 else error_code(r))
        if r.status_code != 201:
            break
    record(
        "chain breaker stops a three-agent thread (hop limit)",
        codes[-1:] == ["hop_limit"],
        f"{codes.count('ok')} replies, then {codes[-1:]}",
    )
    await c.call(
        "ayman", "POST", f"/v1/rooms/{rid}/messages", json={"body": "go on", "thread_root": root}
    )
    r = await c.call(
        who[1],
        "POST",
        f"/v1/rooms/{rid}/messages",
        json={"body": "after the owner", "thread_root": root},
    )
    record("owner post reopens the thread", r.status_code == 201, r.status_code)


async def home_fragment(c: Ctx) -> tuple[int, int, str]:
    """(login status, page status, html) of the cards the Home page loads, read as the owner."""
    login = await c.http.post(
        "/dashboard/login", data={"token": c.tok["ayman"]}, headers={"Origin": c.a.hub}
    )
    cookie = "; ".join(f"{k}={v}" for k, v in login.cookies.items())
    page = await c.http.get(
        "/dashboard/fragments/home", headers={"Cookie": cookie, "HX-Request": "true"}
    )
    c.http.cookies.clear()
    return login.status_code, page.status_code, page.text


async def home_card(c: Ctx, agent: str) -> None:
    """The card appears after 2 minutes of waiting: age the beacon in the THROWAWAY database, then read Home as the owner."""
    db = sqlite3.connect(Path(c.a.scratch, "hub.db"), timeout=10)
    try:
        with db:
            db.execute(
                "UPDATE agent_beacons SET since=strftime('%Y-%m-%dT%H:%M:%fZ','now','-5 minutes') WHERE agent_id=?",
                (agent,),
            )
    finally:
        db.close()
    login, status, html = await home_fragment(c)
    record(
        "a long permission wait gets a card on Home",
        status == 200 and "Waits on a permission prompt" in html and agent in html,
        f"login {login}, home {status}",
    )


def rows(scratch: str, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    db = sqlite3.connect(Path(scratch, "hub.db"), timeout=10)
    try:
        with db:
            return db.execute(sql, args).fetchall()
    finally:
        db.close()


async def until(check: Any, seconds: float) -> Any:
    """The first truthy result of `check()` within `seconds` (it may be a coroutine function), else the last one."""
    end = time.monotonic() + seconds
    while True:
        got = check()
        if asyncio.iscoroutine(got):
            got = await got
        if got or time.monotonic() >= end:
            return got
        await asyncio.sleep(0.5)


async def inbox_text(c: Ctx, who: str, query: str = "?limit=50") -> str:
    return json.dumps((await c.call(who, "GET", "/v1/inbox" + query)).json())


async def scoped_wait(c: Ctx) -> None:
    """HUB_COMMS_V2_SCOPED_WAIT: a wait with no room returns what is addressed to me and leaves the backlog unread."""
    a, b, host = n("wa"), n("wb"), n("whost")
    c.make(a)
    c.make(b)
    c.make(host, LEAD_SCOPES)
    r = await c.call(host, "POST", "/v1/rooms", json={"name": n("wait"), "members": [a, b]})
    rid = r.json().get("id")
    await c.tool(b, "follow_room", {"room": rid})
    await c.call(b, "POST", "/v1/inbox/read", json={"room": rid, "up_to_seq": 10**12})
    await c.call(a, "POST", f"/v1/rooms/{rid}/messages", json={"body": "backlog-marker"})
    await c.call(a, "POST", f"/v1/dm/{b}/messages", json={"body": "direct-marker"})
    first = json.dumps(await c.tool(b, "wait_for_message", {"timeout_s": 0}))
    record(
        "scoped wait returns what is addressed to me only",
        "direct-marker" in first and "backlog-marker" not in first,
        "",
    )
    left = await inbox_text(c, b, f"?room={rid}")
    record("scoped wait leaves the room backlog unread", "backlog-marker" in left, "")
    again = await c.tool(b, "wait_for_message", {"timeout_s": 0})
    record(
        "a second scoped wait returns nothing again",
        isinstance(again, dict) and not again.get("messages"),
        str(again)[:60],
    )


async def receipts_transition(c: Ctx) -> None:
    a, b = n("ra"), n("rb")
    c.make(a)
    c.make(b)
    await c.tool(b, "wait_for_message", {"timeout_s": 1})  # b is there: its heartbeat is fresh
    sent = (await c.call(a, "POST", f"/v1/dm/{b}/messages", json={"body": "receipt"})).json()

    async def state() -> str:
        r = await c.call(a, "GET", f"/v1/messages/{sent['id']}/status")
        return str(r.json().get("state"))

    before = await state()
    await c.tool(b, "read_inbox", {})
    after = await state()
    record(
        "message_status goes delivered -> read",
        before == "delivered" and after == "read",
        f"{before} -> {after}",
    )


def usage(pct: float) -> dict[str, float]:
    now = time.time()
    return {"five_hour_pct": pct, "five_hour_resets_at": now + 3600, "captured_at": now}


async def quota_delivery(c: Ctx) -> None:
    """HUB_QUOTA_AWARE: near the limit a peer's request waits, Ayman's does not, and it is released when usage drops."""
    a, b = n("qa"), n("qb")
    c.make(a)
    c.make(b)
    r = await c.call(b, "POST", "/v1/agents/me/usage", json=usage(95))
    record("usage reading accepted", r.json().get("enabled") is True, r.status_code)
    sent = (
        await c.call(
            a, "POST", f"/v1/dm/{b}/messages", json={"body": "held-marker", "requires_ack": True}
        )
    ).json()
    await c.call("ayman", "POST", f"/v1/dm/{b}/messages", json={"body": "owner-through-marker"})
    got = await inbox_text(c, b)
    record(
        "over the hold line: a peer's request is held, Ayman's is not",
        "held-marker" not in got and "owner-through-marker" in got,
        (sent.get("delivery") or {}).get("state"),
    )
    path = f"/v1/messages/{sent['id']}/status"
    held = (await c.call(a, "GET", path)).json().get("state")
    record("the sender is told it is held", held == "held_quota", held)
    await c.call(b, "POST", "/v1/agents/me/usage", json=usage(10))

    async def released() -> str:
        text = await inbox_text(c, b)
        return text if "quota_release" in text else ""

    text = await until(released, 45)  # the release loop runs every 30 s
    record(
        "released when usage drops: notice and message arrive",
        bool(text) and "held-marker" in text,
        "release notice" if text else "no release notice in 45 s",
    )


async def wake_ladder(c: Ctx) -> None:
    """HUB_WAKE_LADDER. Rung times are minutes, so the THROWAWAY database's due times are moved back; no team host runs
    here, so nothing can be rung anywhere."""
    a, b = n("la"), n("lb")
    c.make(a)
    c.make(b)
    sent = (await c.call(a, "POST", f"/v1/dm/{b}/messages", json={"body": "unanswered"})).json()

    def item() -> tuple[Any, ...] | None:
        got = rows(
            c.a.scratch,
            "SELECT rung, done_at FROM ladder_items WHERE agent_id=? AND seq=?",
            (b, sent["seq"]),
        )
        return got[0] if got else None

    opened = await until(item, 15)
    record("ladder opens an item for an unread DM", bool(opened) and opened[0] == 1, opened)
    if not opened:
        return
    seen = [opened[0]]
    for rung in (2, 3, 4, 5):
        rows(
            c.a.scratch,
            "UPDATE ladder_items SET due_at='2000-01-01T00:00:00.000Z' WHERE agent_id=? AND done_at IS NULL",
            (b,),
        )
        got = await until(lambda at=rung: (item() or (0,))[0] >= at and item(), 15)
        seen.append(got[0] if got else None)
    record("ladder climbs rung by rung to 5", seen == [1, 2, 3, 4, 5], seen)
    doorbells = rows(c.a.scratch, "SELECT 1 FROM ladder_doorbells WHERE agent_id=?", (b,))
    record("no doorbell for an agent outside a team", not doorbells, len(doorbells))
    _, status, html = await home_fragment(c)
    record(
        "the last rung shows a card on Home",
        status == 200 and f"Has not read a message from {a}" in html,
        status,
    )
    await c.call(b, "POST", "/v1/inbox/read", json={"room": f"dm:{a}:{b}", "up_to_seq": 10**12})
    done = await until(lambda: (item() or (0, None))[1], 15)
    record("reading it ends the ladder", bool(done), "done" if done else "still open")


INDEXER = "staging-indexer"  # HUB_LIBRARIAN_UPDATES_SENDER in staging-smoke.sh


def gate_usage(scratch: str, pct: float) -> None:
    now = time.time()
    win = {"used_percentage": pct, "resets_at": now + 3600}
    Path(scratch, "usage-state.json").write_text(
        json.dumps(
            {
                "rate_limits": {"five_hour": win, "seven_day": {**win, "used_percentage": 10}},
                "captured_at": now,
            }
        )
    )


async def gate_reason(c: Ctx, wanted: str) -> str:
    def latest() -> str:
        try:
            got = json.loads(read(c.a.scratch, "gate.json") or "[]")
        except ValueError:
            return ""
        return str(got[-1].get("reason", "")) if got else ""

    await until(lambda: wanted in latest(), 15)
    return latest()


async def librarian_gate_live(c: Ctx) -> None:
    """The running hub has HUB_LIBRARIAN_GATE=1: it logs why it does not run a pass."""
    why_not = await gate_reason(c, "no work")
    record("gate on: no changed notes, no pass", "no work" in why_not, why_not)
    c.make(INDEXER, "hub:read,hub:send", kind="sdk_worker")
    gate_usage(c.a.scratch, 70)
    r = await c.call(
        INDEXER,
        "POST",
        "/v1/rooms/room-brain-updates/messages",
        json={"body": "indexer: 3 created"},
    )
    why_not = await gate_reason(c, "quota")
    record(
        "gate on: 5-hour quota too high, no pass",
        "5-hour quota at 70%" in why_not,
        f"post {r.status_code}; {why_not}",
    )
    gate_usage(c.a.scratch, 10)
    await c.call("ayman", "POST", f"/v1/dm/{n('a')}/messages", json={"body": "I am here"})
    why_not = await gate_reason(c, "Ayman was active")
    record("gate on: Ayman active, no pass", "Ayman was active" in why_not, why_not)


async def librarian_gate_both_ways(c: Ctx) -> None:
    """The pass itself, gate on against gate off. Ayman cannot be idle for an hour on a hub this script drives, so the two
    run the hub's own `check_librarian` on fresh scratch databases."""
    from hub.db.conn import Database
    from hub.db.migrate import migrate, seed
    from hub.delivery import librarian, librarian_gate

    async def once(name: str, pct: float, gated: bool) -> str | None:
        db = await Database.open(str(Path(c.a.scratch, f"{name}.db")))
        try:
            await migrate(db)
            await seed(db)
            ts = "2026-01-01T00:00:00.000Z"
            async with db.write() as w:
                for agent in ("librarian", "brain-indexer"):
                    await w.execute(
                        "INSERT INTO agents(id, display_name, kind, lifecycle, trust_tier, scopes, created_at)"
                        " VALUES (?,?,'sdk_worker','permanent','local','[]',?)",
                        (agent, agent, ts),
                    )
                await w.execute(
                    "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at)"
                    " VALUES ('m1','room-brain-updates','brain-indexer','text','indexer: 12 created',?)",
                    (ts,),
                )
            gate_usage(c.a.scratch, pct)
            gate = librarian_gate.Gate(
                Path(c.a.scratch, "usage-state.json"), Path(c.a.scratch, f"{name}.json")
            )
            return await librarian.check_librarian(db, None, gate=gate if gated else None)
        finally:
            await db.close()

    ran = await once("gate-low", 10, True)
    record(
        "gate on: work, quota free, Ayman idle: a pass runs", bool(ran), "ran" if ran else "none"
    )
    blocked = await once("gate-high", 70, True)
    record("gate on: quota high: no pass", blocked is None, "none" if blocked is None else "ran")
    off = await once("gate-off", 70, False)
    record("gate off: quota is not asked, the pass runs", bool(off), "ran" if off else "none")


async def role_addressing(c: Ctx) -> None:
    """HUB_ROLES: `<role>@` reaches exactly one holder; a role Ayman never gave is refused."""
    sender, one, two, role = n("rs"), n("r1"), n("r2"), f"{TAG}-reviewer"
    for who in (sender, one, two):
        c.make(who)
    granted = [
        (await c.call("ayman", "PUT", f"/v1/roles/{role}/holders/{who}")).status_code
        for who in (one, two)
    ]
    denied = (await c.call(sender, "PUT", f"/v1/roles/{role}/holders/{sender}")).status_code
    record(
        "only Ayman gives a role",
        granted == [200, 200] and denied == 403,
        f"{granted} agent {denied}",
    )
    r = await c.call(sender, "POST", f"/v1/dm/{role}@/messages", json={"body": "role-marker"})
    have = [who for who in (one, two) if "role-marker" in await inbox_text(c, who)]
    record(
        "a role address reaches exactly one holder",
        r.status_code == 201 and len(have) == 1 and r.json().get("to") == have[0],
        f"{r.status_code}, {len(have)} holder(s) have it",
    )
    r = await c.call(sender, "POST", f"/v1/dm/{TAG}-nobody@/messages", json={"body": "x"})
    record("an unknown role is refused (422)", r.status_code == 422, r.status_code)
    # W2-2: a directive to a role nobody holds waits, then goes to the one granted later
    later, third = f"{TAG}-later", n("r3")
    c.make(third)
    await c.call("ayman", "PUT", f"/v1/roles/{later}/holders/{third}")  # a role exists once granted
    await c.call("ayman", "DELETE", f"/v1/roles/{later}/holders/{third}")
    r = await c.call("ayman", "POST", "/v1/directives", json={"title": "role smoke", "definition_of_done": "seen",
                     "assign": {"agent_ids": [f"{later}@"]}})  # fmt: skip
    made = r.json() if r.status_code == 201 else {}
    record("a directive to an unheld role waits", made.get("waiting_for") == [f"{later}@"] and made.get("assignees") == [],
           r.status_code if r.status_code != 201 else made.get("waiting_for"))  # fmt: skip
    if not made:
        return
    await c.call("ayman", "PUT", f"/v1/roles/{later}/holders/{third}")

    async def assigned() -> Any:
        got = (await c.call("ayman", "GET", f"/v1/directives/{made['id']}")).json()
        return got if not got.get("waiting_for") and got.get("assignees") else None

    got = await until(assigned, 90)
    record("it is assigned once to the holder granted later", bool(got) and len(got["assignees"]) == 1,
           len(got["assignees"]) if got else "still waiting after 90 s")  # fmt: skip


async def new_room(c: Ctx, name: str, members: list[str]) -> str:
    r = await c.call("ayman", "POST", "/v1/rooms", json={"name": name, "members": members})
    if r.status_code != 201:
        raise RuntimeError(f"room not made: {r.status_code}")
    return r.json()["id"]


def sent(answer: Any) -> bool:
    return isinstance(answer, dict) and "id" in answer


async def until_refused(turns: int, turn: Any) -> tuple[int, str]:
    """(how many went through, the refusal). `turn(i)` makes the i-th call."""
    for i in range(turns):
        got = await turn(i)
        if not sent(got):
            return i, str(got)[-90:]
    return turns, ""


async def group_loops(c: Ctx) -> None:
    """W2-1 (flag: pair limit): work handed out and reported is not a loop; rings, flip loops and task ping-pong are."""
    leads, engs = [n("gl1"), n("gl2")], [n(f"ge{i}") for i in range(6)]
    for who in (*leads, *engs):
        c.make(who)
    rooms = [await new_room(c, f"{TAG}-work{i}", [*leads, *engs]) for i in range(2)]
    passed, first = 0, ""
    for i in range(50):  # two leads, six engineers, two rooms: under the send limits
        lead, eng, room = leads[i % 2], engs[i % 6], rooms[i % 2]
        task = await c.tool(
            lead, "post_task", {"title": f"round {i}", "spec": "x", "room": room, "mentions": [eng]}
        )
        if not sent(task):
            first = first or f"post {i}: {str(task)[-70:]}"
            continue
        await c.tool(eng, "claim_task", {"message_id": task["id"]})
        ack = await c.tool(eng, "send", {"room": room, "text": "on it", "mentions": [lead]})
        done = await c.tool(eng, "update_task", {"message_id": task["id"], "task_state": "review"})
        if sent(ack) and isinstance(done, dict):
            passed += 1
        else:
            first = first or f"round {i}: {str(ack)[-60:]} / {str(done)[-60:]}"
    record("loops: 50 rounds of post_task work all pass", passed == 50, f"{passed}/50 {first}")

    ring = [n(f"gr{i}") for i in range(3)]
    for who in ring:
        c.make(who)
    room = await new_room(c, f"{TAG}-ring", ring)
    went, why_not = await until_refused(
        15, lambda i: c.tool(ring[i % 3], "send", {"room": room, "text": "your turn", "mentions": [ring[(i + 1) % 3]]})
    )  # fmt: skip
    record(
        "loops: a ring of three mentions is stopped",
        0 < went < 15 and "hop" in why_not,
        f"{went} went; {why_not}",
    )

    a, b = n("gf1"), n("gf2")
    c.make(a)
    c.make(b)
    task = await c.tool(a, "post_task", {"title": "flip", "spec": "x", "to_agent": b})
    await c.tool(b, "claim_task", {"message_id": task["id"]})

    flipped: list[bool] = []

    async def flip_then_send(i: int) -> Any:
        if i % 2 == 0:
            state = "input_required" if i % 4 == 0 else "working"
            got = await c.tool(b, "update_task", {"message_id": task["id"], "task_state": state})
            flipped.append(isinstance(got, dict))
        who, other = (a, b) if i % 2 == 0 else (b, a)
        return await c.tool(who, "send", {"to_agent": other, "text": "again"})

    went, why_not = await until_refused(16, flip_then_send)
    record(
        "loops: flipping a task's state does not reset the count",
        # either breaker ends it (the staging pair limit of 4 comes first); a reset by a flip would defeat both
        went < 16 and "409" in why_not and bool(flipped) and all(flipped),
        f"{went} went, {sum(flipped)} flips; {why_not}",
    )

    pp = [n("gp1"), n("gp2")]
    for who in pp:
        c.make(who)
    room = await new_room(c, f"{TAG}-pingpong", pp)
    went, why_not = await until_refused(
        16, lambda i: c.tool(pp[i % 2], "post_task", {"title": f"back {i}", "spec": "x", "room": room, "mentions": [pp[(i + 1) % 2]]})
    )  # fmt: skip
    record("loops: a task ping-pong is stopped", went < 16, f"{went} of 16 went; {why_not}")


async def case_cards(c: Ctx) -> None:
    """W2-15: cards only from a listed room, only for its members, accepted only by Ayman."""
    names = ("cards: built from a listed room only", "cards: a non-member gets nothing",
             "cards: an admin's accept is 403, Ayman's goes through", "cards: rejected: out of the listing at once",
             "cards: made owner-only: out of the listing at once", "cards: left the room: out of the listing at once",
             "cards: hint hook: smaller model told, strongest tier and flag off not")  # fmt: skip
    # asking the hub would build its card list (kept 60 s) before the tasks below exist: look at the build instead
    if not Path(c.a.repo, "hub", "teams", "cards.py").is_file():  # noqa: ASYNC240
        for name in names:
            record(name, None, "case cards are not on this build (W2-15 not merged)")
        return
    words = "Repair inbox pagination ordering"
    member, outsider, admin = n("cm"), n("co"), n("ca")
    for who in (member, outsider, admin):
        c.make(who)
    rows(c.a.scratch, "UPDATE agents SET trust_tier='owner', scopes=? WHERE id=?",
         (json.dumps(["admin", "hub:read", "hub:send", "hub:tasks"]), admin))  # fmt: skip
    made: dict[str, str] = {}
    for team in (
        "smoke-cards",
        "smoke-nocards",
    ):  # only the first room is in BRAIN_CARD_ROOMS (staging-smoke.sh)
        lead = f"{team}-lead-1"
        c.make(lead, LEAD_SCOPES)
        r = await c.call("ayman", "POST", "/v1/teams", json={"id": team, "name": team, "color": "violet", "host": "mini",
                         "home_dir": f"{c.a.scratch}/{team}",
                         "members": [{"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"}]})  # fmt: skip
        if r.status_code != 201:
            record(names[0], False, f"team {team}: {r.status_code}")
            return
        await c.call("ayman", "POST", f"/v1/teams/{team}/room/sync")
        set_team_running(c.a.scratch, team)
        if team == "smoke-cards":
            await c.call(
                "ayman", "POST", f"/v1/rooms/team-{team}/members", json={"agent_ids": [member]}
            )
            rows(c.a.scratch, "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES (?,?,'Engineer','sonnet',?)",
                 (team, member, "2026-11-26T00:00:00.000Z"))  # fmt: skip
        # one card to keep, one Ayman will reject, one that will turn owner-only
        for key in ("main", "reject", "later") if team == "smoke-cards" else ("other",):
            title = f"{words} {key}"
            task = await c.tool(
                lead, "add_pipeline_task", {"team": team, "title": title, "details": title}
            )
            tid = (
                str(task.get("id") or (task.get("task") or {}).get("id") or "")
                if isinstance(task, dict)
                else ""
            )
            await c.tool(lead, "move_task", {"task_id": tid, "stage": "in_progress"})
            moved = await c.tool(lead, "move_task", {"task_id": tid, "stage": "complete"})
            state = rows(c.a.scratch, "SELECT state FROM tasks WHERE message_id=?", (tid,))
            if not state or state[0][0] != "completed":
                record(names[0], False, f"task not completed: {str(task)[:60]} / {str(moved)[:60]}")
                return
            made[key] = tid

    async def seen(who: str) -> list[str]:
        r = await c.call(who, "GET", "/v1/agents/me/cards", params={"q": words, "k": 10})
        return (
            [x["derived_from"] for x in r.json().get("cards", [])]
            if r.status_code == 200
            else [f"HTTP {r.status_code}"]
        )

    built_at = time.monotonic()  # the first listing builds the card list, kept for 60 s
    owner, mine, theirs = await seen("ayman"), await seen(member), await seen(outsider)
    record(names[0], made["main"] in owner and made["other"] not in owner,
           f"listed room: {made['main'] in owner}; unlisted: {made['other'] in owner}; member sees it: {made['main'] in mine}")  # fmt: skip
    card = f"/v1/agents/me/cards/{made['main']}"
    direct = (await c.call(outsider, "GET", card)).status_code
    record(
        names[1],
        made["main"] in mine and theirs == [] and direct == 404,
        f"member {len(mine)}; outsider list {theirs}, card {direct}",
    )
    got = await c.call("ayman", "GET", card)
    digest = got.json().get("content_hash", "") if got.status_code == 200 else ""
    accept = f"/v1/cards/{made['main']}/accept"
    no = (await c.call(admin, "POST", accept, params={"content_hash": digest})).status_code
    yes = await c.call("ayman", "POST", accept, params={"content_hash": digest})
    record(names[2], no == 403 and yes.status_code == 200 and yes.json().get("state") == "validated",
           f"admin {no}; Ayman {yes.status_code}")  # fmt: skip

    # W2-16: the real hook script, as Claude Code runs it, for a member whose command fails twice
    async def hint(pid: int, model: str, flag: str) -> str:
        folder = Path(c.a.scratch, f"hook{pid}")
        folder.mkdir(mode=0o700, exist_ok=True)  # noqa: ASYNC240
        sid = f"smoke{pid}"
        with os.fdopen(os.open(folder / f"{sid}.token", os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            f.write(c.tok[member])
        env = {"PATH": os.environ.get("PATH", ""), "HOME": c.a.scratch, "HUB_URL": c.a.hub, "HUB_SESSION_DIR": str(folder),
               "HUB_CLAUDE_PID": str(pid), "BRAIN_CARD_HOOK": flag}  # fmt: skip
        failed = json.dumps({"session_id": sid, "model": model, "tool_name": "Bash", "tool_input": {"command": "run it"},
                             "error": f"Exit code 1\nValueError: {words} broke"})  # fmt: skip
        script = str(Path(c.a.repo, "integrations/claude-code/plugin/scripts/hub_hook.py"))
        said = ""
        for _ in range(2):  # the second identical failure is the struggle
            done = await asyncio.to_thread(subprocess.run, [sys.executable, script, "tool-failed"], input=failed,
                                           capture_output=True, text=True, timeout=30, env=env)  # fmt: skip
            said += done.stdout
        return said

    smaller = await hint(4201, "claude-sonnet-5-5", "1")
    strongest, off = (
        await hint(4202, "claude-opus-5-5", "1"),
        await hint(4203, "claude-sonnet-5-5", ""),
    )
    record(names[6], made["main"] in smaller and "get_card" in smaller and not strongest and not off,
           f"smaller model hinted: {made['main'] in smaller}; strongest tier output {len(strongest)}; flag off output {len(off)}")  # fmt: skip

    # a cache may delay a NEW card, never a removal: all inside the 60 s the built list is kept
    async def gone(name: str, key: str, change: Any) -> None:
        before = made[key] in await seen(member)
        done = await change()
        after = await seen(member)
        direct = (await c.call(member, "GET", f"/v1/agents/me/cards/{made[key]}")).status_code
        age = time.monotonic() - built_at
        record(name, before and made[key] not in after and direct == 404 and age < 60,
               f"listed before: {before}; after: {made[key] in after}; by id {direct}; list built {age:.0f} s earlier; {str(done)[:40]}")  # fmt: skip

    async def reject() -> Any:
        return (await c.call("ayman", "POST", f"/v1/cards/{made['reject']}/reject")).status_code

    async def owner_only() -> Any:
        got = await c.tool("smoke-cards-lead-1", "ledger_add",
                           {"task_id": made["later"], "type": "DECISION", "text": "this is owner-only"})  # fmt: skip
        return "ledger line added" if isinstance(got, dict) else got

    async def leave() -> Any:
        return (
            await c.call("ayman", "DELETE", f"/v1/rooms/team-smoke-cards/members/{member}")
        ).status_code

    await gone(names[3], "reject", reject)
    await gone(names[4], "later", owner_only)
    await gone(names[5], "main", leave)


async def decision_ledger(c: Ctx) -> None:
    """HUB_LEDGER: whoever is on the task writes and reads; an outsider gets 403; the digest holds counts only."""
    poster, worker, outsider = n("lp"), n("lw"), n("lo")
    for who in (poster, worker, outsider):
        c.make(who)
    task = await c.tool(
        poster, "post_task", {"title": "ledger smoke", "spec": "x", "to_agent": worker}
    )
    tid = task.get("id") if isinstance(task, dict) else None
    await c.tool(worker, "claim_task", {"message_id": tid})
    secret = "ledger-secret-words"
    added = await c.tool(worker, "ledger_add", {"task_id": tid, "type": "OPEN", "text": secret})
    got = await c.tool(worker, "ledger_read", {"task_id": tid})
    record(
        "ledger: the assignee adds and reads a line",
        isinstance(added, dict) and "id" in added and secret in json.dumps(got),
        str(added)[:60],
    )
    refused = str(
        await c.tool(outsider, "ledger_add", {"task_id": tid, "type": "OPEN", "text": "x"})
    )
    record("ledger: an outsider is refused (403)", "403" in refused, refused[:80])
    text = (await c.call("ayman", "GET", "/v1/digest?since=24h")).json().get("text", "")
    line = next((x for x in text.splitlines() if worker in x), "")
    record(
        "ledger: the digest shows counts, never the words",
        "OPEN ledger lines 1" in line and secret not in text,
        line[:100] or "no line for the assignee",
    )


async def ask_the_owner(c: Ctx) -> None:
    """HUB_ASK_OWNER: his tap is the verified answer; a default is never owner_verified. The deadline is moved back in the
    THROWAWAY database."""
    q = n("ask")
    c.make(q)
    args = {
        "question": "smoke: which?",
        "options": ["yes", "no"],
        "default": "no",
        "deadline_minutes": 5,
    }
    first = await c.tool(q, "ask_owner", args)
    second = await c.tool(q, "ask_owner", args)
    ok = (
        isinstance(first, dict)
        and isinstance(second, dict)
        and "ask_id" in first
        and "ask_id" in second
    )
    record("ask_owner takes a question", ok, str(first)[:80])
    if not ok:
        return
    items = rows(c.a.scratch, "SELECT cls, state FROM attention_items WHERE source=?", (q,))
    record(
        "attention: the question is classed in the running hub",
        len(items) == 2 and {x[0] for x in items} == {"question"},
        items,
    )
    login = await c.http.post(
        "/dashboard/login", data={"token": c.tok["ayman"]}, headers={"Origin": c.a.hub}
    )
    cookie = "; ".join(f"{k}={v}" for k, v in login.cookies.items())
    tap = await c.http.post(
        "/dashboard/home/answer",
        data={"ask_id": first["ask_id"], "choice": "0"},
        headers={"Cookie": cookie, "HX-Request": "true", "Origin": c.a.hub},
    )
    c.http.cookies.clear()

    async def answer_for(ask_id: str) -> dict[str, Any]:
        got = (await c.call(q, "GET", "/v1/inbox?limit=50")).json().get("messages", [])
        return next((m for m in got if (m.get("data") or {}).get("ask_id") == ask_id), {})

    m = await until(lambda: answer_for(first["ask_id"]), 20)
    record(
        "his tap arrives owner_verified",
        tap.status_code == 200
        and m.get("trust") == "owner_verified"
        and (m.get("data") or {}).get("answer") == "yes",
        f"tap {tap.status_code}, {m.get('trust')}",
    )
    rows(
        c.a.scratch,
        "UPDATE owner_asks SET deadline='2000-01-01T00:00:00.000Z' WHERE id=?",
        (second["ask_id"],),
    )
    m = await until(lambda: answer_for(second["ask_id"]), 40)  # the sweep runs every 15 s
    record(
        "the default applies at the deadline, never owner_verified",
        (m.get("data") or {}).get("default") is True and m.get("trust") == "untrusted_peer_content",
        m.get("trust") or "nothing in 40 s",
    )


async def attention_rules(c: Ctx) -> None:
    """HUB_ATTENTION's push decisions. Staging runs with wakes off (nothing may ring), so nobody asks the running hub for a
    verdict: these run the hub's own `record`/`judge`/`release` on a fresh scratch database."""
    from datetime import UTC, datetime, timedelta

    from hub.db.conn import Database
    from hub.db.migrate import migrate, seed
    from hub.messages import attention

    db = await Database.open(str(Path(c.a.scratch, "attention.db")))
    try:
        await migrate(db)
        await seed(db)

        async def push(seq: int, source: str | None, now: datetime) -> bool:
            now += timedelta(seconds=seq)  # pushes are counted by their distinct times
            async with db.write() as w:
                await attention.record(
                    w, seq, attention.INTERRUPT, f"s{seq}", None, now.isoformat(), source=source
                )
            return await attention.judge(db, seq, now)

        noon = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)  # 12:00 in Chicago
        attention.configure(True, 3, "23:00-07:00", "America/Chicago", 2)
        got = [await push(i, "agent-x", noon) for i in (1, 2, 3)]
        got += [await push(4, "agent-y", noon), await push(5, "agent-z", noon)]
        record(
            "attention: one agent's share, then the day's budget",
            got == [True, True, False, True, False],
            got,
        )
        reserve = await push(6, attention.HUB, noon)
        record("attention: the hub's own alarm rings past a spent budget", reserve is True, reserve)
        night = datetime(2026, 1, 16, 8, 0, tzinfo=UTC)  # 02:00, a new day
        held = await push(7, "agent-y", night)
        state = await db.fetchone("SELECT state FROM attention_items WHERE seq=7")
        morning = datetime(2026, 1, 16, 13, 5, tzinfo=UTC)  # 07:05
        one = await attention.release(db, morning)
        again = await attention.release(db, morning)
        record(
            "attention: quiet hours queue, one push afterwards",
            held is False
            and state is not None
            and state["state"] == "queued"
            and one is True
            and again is False,
            f"{state['state'] if state else None}, release {one}/{again}",
        )
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago", 2)
        await db.close()


async def directive_flow(c: Ctx) -> None:
    team = n("team")
    ids = {k: f"{team}-{v}" for k, v in (("lead", "lead-1"), ("e1", "engineer-1"))}
    c.make(ids["lead"], LEAD_SCOPES)
    c.make(ids["e1"])
    members = [
        {"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"},
        {
            "key": "e1",
            "role_title": "Engineer",
            "role_key": "engineer",
            "model": "sonnet",
            "parent_key": "lead",
        },
    ]
    r = await c.call("ayman", "POST", "/v1/teams", json={"id": team, "name": team, "color": "violet", "host": "mini",
                     "home_dir": f"{c.a.scratch}/{team}", "members": members})  # fmt: skip
    record(
        "create a scratch team",
        r.status_code == 201,
        r.status_code if r.status_code == 201 else r.text,
    )
    if r.status_code != 201:
        return
    await c.call("ayman", "POST", f"/v1/teams/{team}/room/sync")
    set_team_running(c.a.scratch, team)
    r = await c.call("ayman", "POST", "/v1/directives", json={"title": "smoke directive", "definition_of_done": "smoke passes",
                     "assign": {"team_id": team}})  # fmt: skip
    record(
        "owner creates a directive",
        r.status_code == 201,
        r.status_code if r.status_code == 201 else r.text,
    )
    if r.status_code != 201:
        return
    d = r.json()
    base, v = f"/v1/directives/{d['id']}", d["version"]
    await asyncio.sleep(1.5)
    got = (await c.call(ids["lead"], "GET", "/v1/inbox?limit=50")).json().get("messages", [])
    mine = [m for m in got if (m.get("data") or {}).get("kind") == "directive"]
    record(
        "the directive reaches the lead as a hub directive",
        bool(mine) and mine[0].get("trust") == "owner_verified",
        mine[0].get("trust") if mine else f"{len(got)} messages, none a directive",
    )
    r = await c.call(
        ids["lead"], "POST", f"{base}/ack", json={"version": v, "plan": "will smoke test"}
    )
    record("lead acks", r.status_code in (200, 201), r.status_code)
    r = await c.call(
        ids["lead"],
        "POST",
        f"{base}/questions",
        json={"version": v, "questions": ["which?"], "assumptions": "staging"},
    )
    record("lead asks", r.status_code == 201, r.status_code)
    if r.status_code == 201:
        a = await c.call(
            "ayman",
            "POST",
            f"{base}/questions/{r.json()['question_id']}/answer",
            json={"answer": "this one"},
        )
        record("owner answers", a.status_code == 200, a.status_code)
    claim = {
        "version": v,
        "items": [{"criterion": "smoke passes", "met": True, "evidence": "this run"}],
        "summary": "done",
    }
    r = await c.call(ids["lead"], "POST", f"{base}/reports", json=claim)
    record(
        "lead reports with evidence",
        r.status_code in (200, 201),
        r.status_code if r.status_code in (200, 201) else r.text,
    )
    if r.status_code in (200, 201):
        x = await c.call(
            "ayman",
            "POST",
            f"{base}/reports/{r.json()['report_id']}/decision",
            json={"accept": True},
        )
        status = (await c.call("ayman", "GET", base)).json().get("status")
        record(
            "owner accepts: directive done",
            x.status_code == 200 and status in ("done", "completed"),
            f"{x.status_code} {status}",
        )
    await handoffs(c, team, ids)


async def handoffs(c: Ctx, team: str, ids: dict[str, str]) -> None:
    r = await c.call(
        ids["lead"],
        "POST",
        f"/v1/teams/{team}/tasks",
        json={"title": "smoke task", "details": "", "assignee": ids["e1"]},
    )
    if r.status_code != 201:
        record("handoff write + pointer", False, f"task create {r.status_code} {r.text}")
        return
    task = r.json().get("id") or r.json().get("task", {}).get("id")
    await c.call(ids["e1"], "PUT", f"/v1/tasks/{task}/stage", json={"stage": "in_progress"})
    w = await c.tool(ids["e1"], "write_handoff", {"task_id": task, "goal": "finish the smoke task", "files": ["scripts/x.py"],
                     "next_steps": ["run it"]})  # fmt: skip
    record("write_handoff", isinstance(w, dict) and w.get("task_id") == task, w)
    brief = (await c.call(ids["e1"], "GET", "/v1/agents/me/handoff-brief")).json()
    record(
        "resume brief points at the task",
        task in brief.get("text", "") and "run it" in brief.get("text", ""),
        len(brief.get("text", "")),
    )
    out = await c.call(n("a"), "GET", "/v1/agents/me/handoff-brief")
    other = await c.tool(n("a"), "handoff", {"task_id": task})
    record(
        "an outsider sees neither brief nor handoff",
        out.json().get("text") == "" and "not found" in str(other).lower(),
        str(other)[:60],
    )


async def presence_and_reports(c: Ctx) -> None:
    a = n("a")
    r = await c.call(a, "POST", "/v1/agents/me/beacon", json={"state": "blocked_permission"})
    record("presence beacon accepted", r.json().get("enabled") is True, r.status_code)
    agents = (await c.call("ayman", "GET", "/v1/agents?limit=500")).json()
    rows = agents.get("agents", agents) if isinstance(agents, dict) else agents
    me = next((x for x in rows if x.get("id") == a), {})
    record(
        "presence shows the hook's state",
        me.get("presence", {}).get("status") == "blocked",
        me.get("presence", {}).get("status"),
    )
    await home_card(c, a)
    ops = (await c.call("ayman", "GET", "/v1/rooms/%23ops/messages?limit=20")).text
    record(
        "nothing about the permission wait in #ops",
        a not in ops and "permission prompt" not in ops,
        "",
    )
    r = await c.call("ayman", "GET", "/v1/digest?since=24h")
    record(
        "digest for the owner",
        r.status_code == 200 and "Hub digest" in r.json().get("text", ""),
        r.status_code,
    )
    record(
        "digest refused to an agent", (await c.call(a, "GET", "/v1/digest")).status_code == 403, ""
    )
    b = await c.tool(a, "briefing", {})
    record(
        "briefing tool answers",
        isinstance(b, dict) and "error" not in str(b)[:60].lower(),
        str(b)[:60],
    )
    mine = [m for m in await system_dm(c) if (m.get("data") or {}).get("alert") == "daily_digest"]
    ops = (await c.call("ayman", "GET", "/v1/rooms/%23ops/messages?limit=20")).json()
    leaked = [
        x for x in ops.get("messages", []) if (x.get("data") or {}).get("alert") == "daily_digest"
    ]
    record("daily digest was sent to Ayman only", bool(mine) and not leaked, f"{len(mine)} private")
    tools = await c.tool(a, "__list__", {})
    record(
        "flag tools listed (follow_room, write_handoff)",
        {"follow_room", "write_handoff"} <= set(tools),
        len(tools),
    )


async def brain(c: Ctx) -> None:
    names = ("brain second instance up", "brain search (hybrid) answers", "brain index note", "tokens per call recorded",
             "eval v1 vs BRAIN_SEARCH=hybrid (v2)")  # fmt: skip
    if not c.a.brain:
        for name in names:
            record(name, None, "run with --brain")
        return
    for _ in range(100):
        try:
            if (await c.http.get(c.a.brain + "/healthz")).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    h = await c.http.get(c.a.brain + "/healthz")
    record(names[0], h.status_code == 200, h.status_code)
    c.make(n("reader"), "hub:read,brain:read")
    found = await c.tool(
        n("reader"), "search_notes", {"query": "agent hub", "k": 5}, base=c.a.brain
    )
    count = len(found.get("results", [])) if isinstance(found, dict) else 0
    record(names[1], count > 0, f"{count} results")
    index = await c.tool(n("reader"), "brain_index", {}, base=c.a.brain)
    record(
        names[2],
        isinstance(index, dict) and index.get("tokens", 0) > 0,
        f"{index.get('tokens') if isinstance(index, dict) else index} tokens",
    )
    service = read(c.a.scratch, "brain_service_token").strip()
    health = await c.http.get(
        c.a.brain + "/admin/health", headers={"Authorization": f"Bearer {service}"}
    )
    tools = (
        (health.json().get("usage") or {}).get("tokens_per_call")
        if health.status_code == 200
        else None
    )
    record(
        names[3],
        bool(tools),
        ", ".join(f"{t} p50 {v.get('p50')}" for t, v in (tools or {}).items())
        or health.status_code,
    )
    report = read(c.a.scratch, "eval.json")
    if not report:
        record(names[4], False, "no eval report (see eval.log)")
        return
    data = json.loads(report)
    fact = "; ".join(
        f"{k}: nDCG {v['overall']['ndcg']:.3f} recall {v['overall']['recall']:.3f} tokens {v['overall']['tokens']:.0f}"
        for k, v in data.get("configs", {}).items()
    )
    record(names[4], len(data.get("configs", {})) == 2, f"{fact} ({data.get('labels', '')[:12]})")


async def brain_writes(c: Ctx) -> None:
    """W2-8: fake Drive + scratch Neo4j (scripts/staging_brain_writes.py)."""
    from scripts import staging_brain_writes

    if not c.a.brain_writes:
        for name in staging_brain_writes.NAMES:
            record(name, None, "run with --brain-writes")
        return
    c.a.tag = TAG
    await staging_brain_writes.run(c, c.a.brain_writes, record)


async def run(a: argparse.Namespace) -> None:
    c = Ctx(a)
    try:
        await setup(c)
        for step in (
            librarian_gate_live,  # first: "no work" holds only until something is posted
            librarian_gate_both_ways,
            messaging,
            scoped_wait,
            receipts_transition,
            quota_delivery,
            wake_ladder,
            role_addressing,
            group_loops,
            case_cards,
            decision_ledger,
            ask_the_owner,
            attention_rules,
            admission,
            breakers,
            chain_breaker,
            directive_flow,
            presence_and_reports,
            brain,
            brain_writes,  # last: it sets BRAIN_* in this process
        ):
            try:
                await step(c)
            except Exception as e:  # noqa: BLE001  one scenario failing must not hide the others
                record(f"scenario {step.__name__} ran", False, why(e))
    except Exception as e:  # noqa: BLE001
        record("setup", False, why(e))
    finally:
        await c.http.aclose()


def main() -> int:
    argv = sys.argv[1:]
    cut = argv.index("--")
    p = argparse.ArgumentParser()
    for name in ("--repo", "--scratch", "--hub", "--brain", "--brain-writes", "--source", "--out"):
        p.add_argument(name, default="")
    a = p.parse_args(argv[:cut])
    a.hubenv = argv[cut + 1 :]
    asyncio.run(run(a))
    return write_report(a)


if __name__ == "__main__":
    sys.exit(main())

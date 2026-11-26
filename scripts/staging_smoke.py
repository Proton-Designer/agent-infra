"""Scenarios for scripts/staging-smoke.sh (TASK-240). Runs against the throwaway hub only; prints and writes a PASS/FAIL table.
Tokens stay in memory; the report holds names of checks and short facts, never message text from the copied database."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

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
    for name, flag in (
        ("wake ladder", "hub/delivery/ladder.py"),
        ("quota-aware delivery", "hub/delivery/quota.py"),
    ):
        here = Path(a.repo, flag).is_file()
        record(
            name,
            None,
            "present: no live scenario here (covered by its tests)"
            if here
            else "not in this checkout",
        )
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
    # peek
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
        "the breaker notice reaches Ayman privately",
        bool(told) and f"{p}:{q}" not in ops,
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
    login = await c.http.post(
        "/dashboard/login", data={"token": c.tok["ayman"]}, headers={"Origin": c.a.hub}
    )
    cookie = "; ".join(f"{k}={v}" for k, v in login.cookies.items())
    # the cards are the fragment the Home page loads
    page = await c.http.get(
        "/dashboard/fragments/home", headers={"Cookie": cookie, "HX-Request": "true"}
    )
    c.http.cookies.clear()
    record(
        "a long permission wait gets a card on Home",
        page.status_code == 200
        and "Waits on a permission prompt" in page.text
        and agent in page.text,
        f"login {login.status_code}, home {page.status_code}",
    )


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


async def run(a: argparse.Namespace) -> None:
    c = Ctx(a)
    try:
        await setup(c)
        for step in (
            messaging,
            admission,
            breakers,
            chain_breaker,
            directive_flow,
            presence_and_reports,
            brain,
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
    for name in ("--repo", "--scratch", "--hub", "--brain", "--source", "--out"):
        p.add_argument(name, default="")
    a = p.parse_args(argv[:cut])
    a.hubenv = argv[cut + 1 :]
    asyncio.run(run(a))
    return write_report(a)


if __name__ == "__main__":
    sys.exit(main())

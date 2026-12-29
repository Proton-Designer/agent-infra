"""Public OAuth smoke test (TASK-066): proves the claude.ai-style connector path end to end, then cleans up.

    HUB_TOKEN_ADMIN=... scripts/oauth-smoke.sh [--base https://mini.tail497910.ts.net] [--private http://127.0.0.1:8700]
                                              [--db PATH] [--client-id https://host/client.json] [--keep]

Run ON THE MINI. Steps (PASS/FAIL/SKIP table; exit 0 = no FAIL, 1 = a FAIL, 2 = setup error):
  discovery  protected-resource metadata + authorization-server metadata over the PUBLIC url
  register   the hub has NO Dynamic Client Registration (by design: clients are Client ID Metadata Documents, an https URL
             whose document the hub fetches). Default: seed a clearly named test client "oauth-smoke-<marker>" into the
             hub's client cache (hub.db; that skips only the document fetch). With --client-id https://... you host the
             document yourself and the real fetch path is exercised.
  authorize  GET /oauth/authorize with PKCE S256 -> a waiting page (request id and secret are read from it, never printed)
  approve    POST the PRIVATE dashboard approve route as ayman (owner token, same-origin + HX-Request: what the Security
             page does), scopes hub:read hub:send
  token      poll -> redirect with the code (iss and state checked) -> POST /oauth/token (PKCE verifier)
  mcp        PUBLIC /mcp: initialize, tools/list (every tool is public-tier, none of the private-only ones), whoami (tier
             public, only the granted scopes), ONE harmless DM to ayman "oauth smoke <marker>"
  revoke     (skipped with --keep) revoke the connection from the private dashboard, the same token then gets 401 on
             /mcp, the refresh token no longer works, the seeded test client row is removed
No token, code, secret or request id is ever printed; the DM text is a fixed phrase plus the random marker."""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

# `uv run python scripts/x.py` puts scripts/ (not the repo) on sys.path, so `import hub` needs the repo root added here
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_BASE = "https://mini.tail497910.ts.net"
DEFAULT_PRIVATE = "http://127.0.0.1:8700"
CALLBACK = "http://127.0.0.1:8765/callback"  # loopback redirect: never contacted, the script reads the code itself
SCOPES = ("hub:read", "hub:send")
COOKIE = "hub_session"


@dataclass
class Row:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str = ""


@dataclass
class Ctx:
    pub: httpx.AsyncClient  # base = the public origin
    priv: httpx.AsyncClient  # base = the private hub (loopback)
    admin: str
    base: str
    marker: str
    keep: bool = False
    seed: Callable[[dict[str, Any]], None] | None = None
    unseed: Callable[[str], None] | None = None
    client_id: str | None = None  # a hosted document (real CIMD fetch); None = seed one
    public_tools: set[str] = field(default_factory=set)
    all_tools: set[str] = field(default_factory=set)
    rows: list[Row] = field(default_factory=list)
    # run state (secrets stay in here, never in a Row)
    verifier: str = ""
    rid: str = ""
    secret: str = ""
    access: str = ""
    refresh: str = ""
    agent: str = ""
    seeded: str | None = None

    def add(self, name: str, ok: bool, detail: str) -> bool:
        self.rows.append(Row(name, "PASS" if ok else "FAIL", detail))
        return ok

    def skip(self, name: str, why: str) -> None:
        self.rows.append(Row(name, "SKIP", why))


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    return verifier, challenge


def owner_headers(c: Ctx) -> dict[str, str]:
    host = urlsplit(str(c.priv.base_url)).netloc
    scheme = urlsplit(str(c.priv.base_url)).scheme
    return {"Cookie": f"{COOKIE}={c.admin}", "HX-Request": "true", "Origin": f"{scheme}://{host}"}


def parse_rpc(r: httpx.Response) -> Any:
    ct = r.headers.get("content-type", "")
    if "event-stream" in ct:
        for line in r.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        return None
    return r.json() if r.content else None


async def rpc(
    c: Ctx, method: str, params: dict[str, Any] | None, session: dict[str, str], rid: int | None
) -> tuple[int, Any]:
    headers = {"Authorization": f"Bearer {c.access}", "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json", **session}  # fmt: skip
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        body["id"] = rid
    if params is not None:
        body["params"] = params
    r = await c.pub.post("/mcp", json=body, headers=headers)
    if "mcp-session-id" in r.headers:
        session["mcp-session-id"] = r.headers["mcp-session-id"]
    try:
        return r.status_code, parse_rpc(r)
    except ValueError:
        return r.status_code, None


def tool_result(obj: Any) -> dict[str, Any] | None:
    try:
        res = obj["result"]
        if res.get("isError"):
            return None
        return json.loads(res["content"][0]["text"])
    except (KeyError, TypeError, ValueError, IndexError):
        return None


# ---------------------------------------------------------------------------------------------- steps
async def discovery(c: Ctx) -> bool:
    r1 = await c.pub.get("/.well-known/oauth-protected-resource/mcp")
    r2 = await c.pub.get("/.well-known/oauth-authorization-server")
    try:
        prm, asm = r1.json(), r2.json()
    except ValueError:
        return c.add(
            "discovery",
            False,
            f"metadata is not JSON (HTTP {r1.status_code}/{r2.status_code}): is HUB_PUBLIC_OAUTH_ENABLED on?",
        )
    problems = []
    if r1.status_code != 200 or prm.get("resource") != c.base + "/mcp":
        problems.append("protected-resource document does not name <base>/mcp")
    if not prm.get("authorization_servers"):
        problems.append("authorization_servers is empty (OAuth server off?)")
    if r2.status_code != 200 or asm.get("issuer") != c.base:
        problems.append("authorization-server issuer is not the public origin")
    if asm.get("code_challenge_methods_supported") != ["S256"]:
        problems.append("PKCE S256 only is not advertised")
    for k in ("authorization_endpoint", "token_endpoint", "revocation_endpoint"):
        if not str(asm.get(k, "")).startswith(c.base + "/"):
            problems.append(f"{k} is not under the public origin")
    note = "" if "registration_endpoint" not in asm else " (a registration endpoint is advertised)"
    return c.add(
        "discovery",
        not problems,
        "; ".join(problems) or f"PRM + AS metadata ok, no DCR (client ID metadata documents){note}",
    )


async def register(c: Ctx) -> bool:
    if c.client_id:
        c.seeded = None
        return c.add(
            "register",
            True,
            "using the hosted client document you gave (the hub fetches it: real CIMD path)",
        )
    if c.seed is None:
        return c.add(
            "register", False, "cannot seed a test client (no --db) and no --client-id given"
        )
    cid = f"https://oauth-smoke-{c.marker}.example.com/client.json"
    try:
        # off the event loop: a blocking write here would freeze a hub running in this process (the tests) mid-transaction
        await asyncio.to_thread(
            c.seed,
            {
                "client_id": cid,
                "client_name": f"oauth-smoke-{c.marker}",
                "redirect_uris": [CALLBACK],
            },
        )
    except Exception as e:  # noqa: BLE001
        return c.add("register", False, f"seeding the client failed ({type(e).__name__})")
    c.client_id, c.seeded = cid, cid
    return c.add(
        "register",
        True,
        f"test client oauth-smoke-{c.marker} seeded in the hub's client cache (document fetch skipped)",
    )


async def authorize(c: Ctx) -> bool:
    c.verifier, challenge = pkce()
    params = {"response_type": "code", "client_id": c.client_id, "redirect_uri": CALLBACK, "state": "smoke-" + c.marker,
              "code_challenge": challenge, "code_challenge_method": "S256", "scope": " ".join(SCOPES),
              "resource": c.base + "/mcp"}  # fmt: skip
    r = await c.pub.get("/oauth/authorize", params=params)
    m_id = re.search(r'data-id="([^"]+)"', r.text)
    m_secret = re.search(r'data-secret="([^"]+)"', r.text)
    if r.status_code != 200 or not m_id or not m_secret:
        return c.add(
            "authorize",
            False,
            f"no waiting page (HTTP {r.status_code}); the client document may not be fetchable or the redirect_uri is not registered",
        )
    c.rid, c.secret = m_id.group(1), m_secret.group(1)
    return c.add("authorize", True, "waiting page served; approval is pending")


async def approve(c: Ctx) -> bool:
    r = await c.priv.post(
        f"/dashboard/oauth/{c.rid}/approve",
        data={"scope": list(SCOPES), "kind": "claude_app"},
        headers=owner_headers(c),
    )
    if r.status_code != 200:
        return c.add(
            "approve",
            False,
            f"the private dashboard refused the approval (HTTP {r.status_code}): is HUB_TOKEN_ADMIN the owner token?",
        )
    if re.search(r"invalid_|confirm_required|no such pending", r.text):
        return c.add(
            "approve", False, "the approval was rejected by the hub (see the Security page)"
        )
    return c.add(
        "approve",
        True,
        "approved as ayman via the private dashboard route (scopes hub:read hub:send)",
    )


async def get_token(c: Ctx) -> bool:
    r = await c.pub.post("/oauth/poll", json={"id": c.rid, "secret": c.secret})
    try:
        out = r.json()
    except ValueError:
        out = {}
    redirect = out.get("redirect")
    if r.status_code != 200 or out.get("status") != "approved" or not redirect:
        return c.add(
            "token",
            False,
            f"poll did not return an approved redirect (HTTP {r.status_code}, status {out.get('status')})",
        )
    q = parse_qs(urlsplit(redirect).query)
    if q.get("state") != ["smoke-" + c.marker] or q.get("iss") != [c.base] or not q.get("code"):
        return c.add("token", False, "the redirect lacks the right state/iss/code")
    t = await c.pub.post("/oauth/token", data={"grant_type": "authorization_code", "code": q["code"][0], "client_id": c.client_id,
                                               "redirect_uri": CALLBACK, "code_verifier": c.verifier, "resource": c.base + "/mcp"})  # fmt: skip
    try:
        tok = t.json()
    except ValueError:
        tok = {}
    if (
        t.status_code != 200
        or not tok.get("access_token")
        or str(tok.get("token_type", "")).lower() != "bearer"
    ):
        return c.add(
            "token",
            False,
            f"token exchange failed (HTTP {t.status_code}, {tok.get('error', 'no error field')})",
        )
    c.access, c.refresh = tok["access_token"], tok.get("refresh_token", "")
    return c.add(
        "token",
        True,
        f"code exchanged with PKCE; bearer token issued (expires_in {tok.get('expires_in', '?')} s, refresh token {'present' if c.refresh else 'MISSING'})",
    )


async def mcp(c: Ctx) -> bool:
    session: dict[str, str] = {}
    st, init = await rpc(
        c,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "oauth-smoke", "version": "1"},
        },
        session,
        1,
    )
    if st != 200 or not isinstance(init, dict) or "result" not in init:
        return c.add("mcp initialize", False, f"public /mcp initialize failed (HTTP {st})")
    c.add("mcp initialize", True, "public /mcp accepted the OAuth token")
    await rpc(c, "notifications/initialized", None, session, None)
    st, lst = await rpc(c, "tools/list", {}, session, 2)
    try:
        names = {t["name"] for t in lst["result"]["tools"]}
    except (KeyError, TypeError):
        names = set()
    private_only = c.all_tools - c.public_tools
    leak = sorted(names & private_only)
    unknown = sorted(names - c.all_tools)
    ok = st == 200 and bool(names) and not leak and not unknown
    c.add(
        "mcp tools/list",
        ok,
        f"{len(names)} tools, all public-tier"
        if ok
        else f"HTTP {st}; private-only tools exposed: {leak}; unknown: {unknown}",
    )
    st, w = await rpc(c, "tools/call", {"name": "whoami", "arguments": {}}, session, 3)
    me = tool_result(w) or {}
    c.agent = str(me.get("id", ""))
    granted = set(me.get("scopes", []))
    ok = st == 200 and me.get("tier") == "public" and granted == set(SCOPES) and bool(c.agent)
    c.add(
        "mcp whoami",
        ok,
        f"tier {me.get('tier')}, scopes {sorted(granted)}" if me else f"whoami failed (HTTP {st})",
    )
    text = f"oauth smoke {c.marker}"
    st, s = await rpc(
        c,
        "tools/call",
        {"name": "send", "arguments": {"to_agent": "ayman", "text": text}},
        session,
        4,
    )
    sent = tool_result(s)
    return c.add(
        "mcp send DM",
        st == 200 and bool(sent),
        "one DM to ayman sent under the public limits"
        if sent
        else f"send failed (HTTP {st}); public senders can DM only owner/local agents",
    )


async def revoke(c: Ctx) -> None:
    if c.keep:
        c.skip("revoke", "--keep: the connection, its agent and the test client are left in place")
        return
    if not c.agent:
        c.skip("revoke", "no agent id learned (whoami failed): revoke it on the Security page")
        return
    r = await c.priv.post(
        f"/dashboard/oauth/connections/{c.agent}/revoke", headers=owner_headers(c)
    )
    ok = r.status_code == 200 and "not an OAuth connection" not in r.text
    c.add(
        "revoke",
        ok,
        "connection revoked from the private dashboard"
        if ok
        else f"revoke refused (HTTP {r.status_code})",
    )
    st, _ = await rpc(c, "tools/list", {}, {}, 9)
    c.add(
        "revoked token",
        st == 401,
        "the same token now gets 401 on /mcp" if st == 401 else f"expected 401, got HTTP {st}",
    )
    if c.refresh and c.client_id:
        t = await c.pub.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": c.refresh,
                "client_id": c.client_id,
                "resource": c.base + "/mcp",
            },
        )
        c.add(
            "revoked refresh",
            t.status_code == 400,
            "the refresh token no longer works"
            if t.status_code == 400
            else f"expected 400, got HTTP {t.status_code}",
        )


async def run(c: Ctx) -> list[Row]:
    try:
        steps: list[tuple[str, Callable[..., Any]]] = [("discovery", discovery), ("register", register), ("authorize", authorize),
                                                       ("approve", approve), ("token", get_token), ("mcp", mcp)]  # fmt: skip
        failed = False
        for name, fn in steps:
            if failed:
                c.skip(name, "an earlier step failed")
                continue
            res = fn(c)
            ok = await res if asyncio.iscoroutine(res) else res
            if not ok:
                failed = True
        if c.access and not c.keep or (c.agent and not c.keep):
            await revoke(c)
        elif c.keep:
            c.skip(
                "revoke", "--keep: the connection, its agent and the test client are left in place"
            )
        else:
            c.skip("revoke", "nothing was connected")
    finally:
        if c.seeded and not c.keep and c.unseed:
            try:
                await asyncio.to_thread(c.unseed, c.seeded)
            except Exception:  # noqa: BLE001
                c.rows.append(
                    Row(
                        "cleanup",
                        "FAIL",
                        "could not remove the seeded test client from the hub's client cache",
                    )
                )
    return c.rows


def render(rows: list[Row]) -> str:
    w = max((len(r.name) for r in rows), default=4)
    out = [f"{'STEP'.ljust(w)}  RESULT  DETAIL"] + [
        f"{r.name.ljust(w)}  {r.status.ljust(6)}  {r.detail}" for r in rows
    ]
    out.append(
        "OVERALL: " + ("PASS" if rows and not any(r.status == "FAIL" for r in rows) else "FAIL")
    )
    return "\n".join(out)


def tool_sets() -> tuple[set[str], set[str]]:
    from hub.mcp import tools

    return {n for n, s in tools.REGISTRY.items() if s.public}, set(tools.REGISTRY)


def default_db() -> Path:
    data = Path(
        os.environ.get("AGENT_INFRA_DATA") or "~/Library/Application Support/agent-infra"
    ).expanduser()
    return data / "hub" / "hub.db"


def db_seeders(path: Path) -> tuple[Callable[[dict[str, Any]], None], Callable[[str], None]]:
    from hub.auth.tokens import in_seconds
    from hub.db.util import now

    def seed(meta: dict[str, Any]) -> None:
        con = sqlite3.connect(path, timeout=10)
        try:
            con.execute("INSERT OR REPLACE INTO oauth_clients(client_id,name,redirect_uris,fetched_at,expires_at) VALUES (?,?,?,?,?)",
                        (meta["client_id"], meta["client_name"], json.dumps(meta["redirect_uris"]), now(), in_seconds(3600)))  # fmt: skip
            con.commit()
        finally:
            con.close()

    def unseed(client_id: str) -> None:
        con = sqlite3.connect(path, timeout=10)
        try:
            con.execute("DELETE FROM oauth_clients WHERE client_id=?", (client_id,))
            con.commit()
        finally:
            con.close()

    return seed, unseed


def check_url(url: str, *, public: bool) -> str:
    u = urlsplit(url)
    loopback = (u.hostname or "") in ("127.0.0.1", "localhost", "::1")
    if public and not (u.scheme == "https" and not loopback):
        raise ValueError("--base must be the public https origin")
    if not public and not (u.scheme == "https" or (u.scheme == "http" and loopback)):
        raise ValueError("--private must be https or loopback http")
    if u.path not in ("", "/") or u.query:
        raise ValueError("give an origin only (no path)")
    return url.rstrip("/")


def parse(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--base", default=os.environ.get("HUB_PUBLIC_BASE_URL", DEFAULT_BASE))
    ap.add_argument("--private", default=DEFAULT_PRIVATE)
    ap.add_argument(
        "--db",
        default=None,
        help="hub.db for seeding the test client (default: the production path)",
    )
    ap.add_argument(
        "--client-id",
        default=None,
        help="a hosted client metadata document URL (tests the real fetch)",
    )
    ap.add_argument("--keep", action="store_true")
    return ap.parse_args(argv)


async def amain(a: argparse.Namespace, admin: str) -> int:
    pub_set, all_set = tool_sets()
    seed = unseed = None
    if not a.client_id:
        db = Path(a.db) if a.db else default_db()
        if not db.exists():
            print(
                f"hub database not found at {db}: pass --db, or --client-id with a hosted document",
                file=sys.stderr,
            )
            return 2
        seed, unseed = db_seeders(db)
    async with (
        httpx.AsyncClient(base_url=a.base, timeout=30, follow_redirects=False) as pub,
        httpx.AsyncClient(base_url=a.private, timeout=30, follow_redirects=False) as priv,
    ):
        c = Ctx(
            pub,
            priv,
            admin,
            a.base,
            secrets.token_hex(3),
            a.keep,
            seed,
            unseed,
            a.client_id,
            pub_set,
            all_set,
        )
        rows = await run(c)
    print(render(rows))
    return 0 if not any(r.status == "FAIL" for r in rows) else 1


def main(argv: list[str] | None = None) -> int:
    a = parse(argv)
    try:
        a.base, a.private = check_url(a.base, public=True), check_url(a.private, public=False)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    admin = os.environ.get("HUB_TOKEN_ADMIN", "")
    if not admin:
        print("set HUB_TOKEN_ADMIN (the owner token; it is never printed)", file=sys.stderr)
        return 2
    return asyncio.run(amain(a, admin))


if __name__ == "__main__":
    sys.exit(main())

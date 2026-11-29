"""Brain page read model (docs/70-control-center.md section 3 and 6): graph stats, indexer health, recent changes,
unresolved links, read from brain-mcp over loopback HTTP with a dedicated READ-ONLY hub token and cached for 60 s.

Pointers only: titles, types, domains, counts and Drive links. No note body ever passes through here (the token has
`brain:read`, not `brain:read_content`, and no tool that returns content is called). Everything shown is passed through
an allow-list and `clean()` (untrusted text from Drive); failures are short reason codes, never exception text.

Setup: create a hub agent `console-brain` (tier local, scopes `brain:read` only), put its token in
`<data>/secrets/console_brain_token` (0600) or HUB_CONSOLE_BRAIN_TOKEN_FILE; HUB_BRAIN_MCP_URL defaults to
http://127.0.0.1:8710/mcp. Without the token the page says so instead of failing."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.console.service import ago
from hub.console.text import clean

OK_TTL_S = 60.0
FAIL_TTL_S = 15.0
CALL_TIMEOUT_S = 8.0
RECENT, UNRESOLVED = 10, 10
SEARCH_K = 10
_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
SearchFetch = Callable[[str], Awaitable[dict[str, Any]]]
DRIVE_HOSTS = ("drive.google.com", "docs.google.com")
Fetch = Callable[
    [], Awaitable[dict[str, Any]]
]  # -> {"stats": ..., "recent": ..., "unresolved": ...} (raw tool output)


def brain_url(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    url = e.get("HUB_BRAIN_MCP_URL", "http://127.0.0.1:8710").rstrip("/")
    return url if url.endswith("/mcp") else url + "/mcp"


def token_path(env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    explicit = e.get("HUB_CONSOLE_BRAIN_TOKEN_FILE")
    if explicit:
        return Path(explicit).expanduser()
    data = Path(e.get("HUB_DB_PATH", "data/hub.db")).expanduser().parent
    return data / "secrets" / "console_brain_token"


def _loopback_or_https(url: str) -> bool:
    u = urlsplit(url)
    return u.scheme == "https" or (
        u.scheme == "http" and (u.hostname or "") in ("127.0.0.1", "localhost", "::1")
    )


class BrainFetchError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def mcp_fetch(
    url: str, token: str
) -> dict[str, Any]:  # pragma: no cover - needs a live brain-mcp
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def call(s: ClientSession, name: str, args: dict[str, Any]) -> Any:
        res = await s.call_tool(name, args)
        text = getattr(res.content[0], "text", "") if res.content else ""
        if res.is_error:
            raise BrainFetchError("tool_error")
        return json.loads(text)

    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"}, timeout=CALL_TIMEOUT_S)
    try:
        async with http, streamable_http_client(url, http_client=http) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                return {
                    "stats": await call(s, "graph_stats", {}),
                    "recent": await call(s, "recent_changes", {"limit": RECENT}),
                    "unresolved": await call(s, "unresolved_links", {"limit": UNRESOLVED}),
                }
    except BrainFetchError:
        raise
    except Exception as e:
        name = type(e).__name__
        raise BrainFetchError(
            "unauthorized" if "401" in str(e) or "Unauthorized" in name else "unreachable"
        ) from None


async def mcp_search(
    url: str, token: str, query: str
) -> dict[str, Any]:  # pragma: no cover - needs a live brain-mcp
    """One `search_notes` call (hybrid, falls back to text): titles and pointers only."""
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"}, timeout=CALL_TIMEOUT_S)
    try:
        async with http, streamable_http_client(url, http_client=http) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool("search_notes", {"query": query, "k": SEARCH_K})
                text = getattr(res.content[0], "text", "") if res.content else ""
                if res.is_error:
                    raise BrainFetchError("tool_error")
                return json.loads(text)
    except BrainFetchError:
        raise
    except Exception as e:
        name = type(e).__name__
        raise BrainFetchError(
            "unauthorized" if "401" in str(e) or "Unauthorized" in name else "unreachable"
        ) from None


def shape_search(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Allow-list the search rows into display values (titles and pointers: never a note body)."""
    return [
        {
            "id": r["drive_id"] if isinstance(r.get("drive_id"), str) and len(r["drive_id"]) <= 200 else None,
            "title": clean(r.get("title"), 90), "type": clean(r.get("type"), 20), "domain": clean(r.get("domain"), 30),
            "when": ago(r["modified_time"]) if isinstance(r.get("modified_time"), str) else "",
            "link": _drive_link(r.get("web_url")) or _file_link(r.get("drive_id")),
        }
        for r in ((raw.get("results") or [])[:SEARCH_K])
        if isinstance(r, dict)
    ]  # fmt: skip


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _drive_link(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    u = urlsplit(url)
    return (
        url
        if u.scheme == "https" and (u.hostname or "") in DRIVE_HOSTS and len(url) < 300
        else None
    )


def _file_link(drive_id: Any) -> str | None:
    """A capped search hit (BRAIN_BUDGETS) has no web_url: Drive opens any file by its id."""
    if not isinstance(drive_id, str) or not _DRIVE_ID.fullmatch(drive_id):
        return None
    return f"https://drive.google.com/open?id={drive_id}"


def shape(raw: dict[str, Any]) -> dict[str, Any]:
    """Allow-list the tool outputs into display values. Unknown keys are never read."""
    st = (raw.get("stats") or {}).get("stats") or {}
    run = st.get("last_run") if isinstance(st.get("last_run"), dict) else None
    age = (raw.get("stats") or {}).get("index_age_s")
    stats = {
        "notes": _int(st.get("notes")), "domains": _int(st.get("domains")),
        "folders": _int(st.get("folders")), "tags": _int(st.get("tags")), "stubs": _int(st.get("stubs")),
        "lag": None if not isinstance(age, (int, float)) else _lag(float(age)),
        "lag_bad": isinstance(age, (int, float)) and age > 3600,
        "run": None if run is None else {
            "kind": clean(run.get("kind"), 20), "finished": ago(run["finished_at"]) if run.get("finished_at") else "running",
            "changes": _int(run.get("changes")), "errors": _int(run.get("errors")),
        },
    }  # fmt: skip
    recent = [
        {
            "title": clean(r.get("title"), 80), "type": clean(r.get("type"), 20), "domain": clean(r.get("domain"), 30),
            "when": ago(r["modified_time"]) if isinstance(r.get("modified_time"), str) else "?",
            "link": _drive_link(r.get("web_url")), "superseded": bool(r.get("superseded")),
        }
        for r in ((raw.get("recent") or {}).get("results") or [])[:RECENT]
        if isinstance(r, dict)
    ]  # fmt: skip
    unresolved = [
        {
            "name": clean(r.get("name"), 60), "referrers": _int(r.get("referrers")) or 0,
            "from": [clean(x.get("title"), 40) for x in (r.get("linked_from") or [])[:3] if isinstance(x, dict)],
        }
        for r in ((raw.get("unresolved") or {}).get("results") or [])[:UNRESOLVED]
        if isinstance(r, dict)
    ]  # fmt: skip
    return {"stats": stats, "recent": recent, "unresolved": unresolved}


def _lag(s: float) -> str:
    return (
        f"{int(s)} s" if s < 120 else f"{int(s // 60)} min" if s < 7200 else f"{int(s // 3600)} h"
    )


class BrainView:
    """Cached snapshot of the brain for the console. `fetch` is injectable (tests); the default talks MCP."""

    def __init__(
        self,
        fetch: Fetch | None = None,
        clock: Callable[[], float] = time.monotonic,
        search_fetch: SearchFetch | None = None,
    ) -> None:
        self._fetch, self._clock, self._search_fetch = fetch, clock, search_fetch
        self._at = 0.0
        self._ttl = 0.0
        self._val: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    async def _raw(self) -> dict[str, Any]:
        if self._fetch is not None:
            return await self._fetch()
        url = brain_url()
        if not _loopback_or_https(url):
            raise BrainFetchError("bad_url")
        try:
            token = await asyncio.to_thread(read_secret_file, token_path())
        except SecretFileError:
            raise BrainFetchError("token_file") from None
        if not token:
            raise BrainFetchError("no_token")
        return await asyncio.wait_for(mcp_fetch(url, token), CALL_TIMEOUT_S + 2)

    async def search(self, query: str) -> dict[str, Any]:
        """Search the Brain (titles and Drive links only), owner-triggered from the console. Never raises: a reason code instead."""
        q = " ".join(query.split())[:200]
        if not q:
            return {"ok": True, "reason": None, "q": "", "results": []}
        try:
            if self._search_fetch is not None:
                raw = await self._search_fetch(q)
            else:
                url = brain_url()
                if not _loopback_or_https(url):
                    raise BrainFetchError("bad_url")
                try:
                    token = await asyncio.to_thread(read_secret_file, token_path())
                except SecretFileError:
                    raise BrainFetchError("token_file") from None
                if not token:
                    raise BrainFetchError("no_token")
                raw = await asyncio.wait_for(mcp_search(url, token, q), CALL_TIMEOUT_S + 2)
            return {"ok": True, "reason": None, "q": q, "results": shape_search(raw)}
        except BrainFetchError as e:
            return {"ok": False, "reason": e.reason, "q": q, "results": []}
        except TimeoutError:
            return {"ok": False, "reason": "timeout", "q": q, "results": []}
        except Exception:  # never a traceback or exception text on the page
            return {"ok": False, "reason": "error", "q": q, "results": []}

    async def snapshot(self) -> dict[str, Any]:
        async with self._lock:
            now = self._clock()
            if self._val is not None and now - self._at < self._ttl:
                return self._val
            try:
                val = {"ok": True, "reason": None, **shape(await self._raw())}
                ttl = OK_TTL_S
            except BrainFetchError as e:
                val, ttl = (
                    {
                        "ok": False,
                        "reason": e.reason,
                        "stats": None,
                        "recent": [],
                        "unresolved": [],
                    },
                    FAIL_TTL_S,
                )
            except TimeoutError:
                val, ttl = (
                    {
                        "ok": False,
                        "reason": "timeout",
                        "stats": None,
                        "recent": [],
                        "unresolved": [],
                    },
                    FAIL_TTL_S,
                )
            except Exception:  # never a traceback or exception text on the page
                val, ttl = (
                    {"ok": False, "reason": "error", "stats": None, "recent": [], "unresolved": []},
                    FAIL_TTL_S,
                )
            self._val, self._at, self._ttl = val, now, ttl
            return val


REASONS = {
    "no_token": "no brain token configured",
    "token_file": "the brain token file is missing or not private (0600)",
    "unauthorized": "brain-mcp refused the token (rotate it / check scopes: brain:read only)",
    "unreachable": "brain-mcp is not reachable on loopback",
    "timeout": "brain-mcp did not answer in time",
    "bad_url": "HUB_BRAIN_MCP_URL must be https or loopback http",
    "tool_error": "a brain tool returned an error",
    "error": "unexpected error",
}


def view_of(app_state: Any) -> BrainView:
    v = getattr(app_state, "console_brain", None)
    if v is None:
        v = app_state.console_brain = BrainView()
    return v


def neo4j_browser_url() -> str | None:
    """The tailnet Neo4j Browser link, shown only when HUB_CONSOLE_NEO4J_URL is an https URL."""
    u = os.environ.get("HUB_CONSOLE_NEO4J_URL", "").strip()
    return u if u.startswith("https://") and len(u) < 200 and urlsplit(u).hostname else None

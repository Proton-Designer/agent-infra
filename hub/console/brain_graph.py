"""The Brain page's live knowledge graph (TASK-131): the hub console fetches `graph_snapshot` / `graph_changes` from brain-mcp with
the read-only console-brain token (hub/console/brain.py: no `brain:read_content`, so no note text can come back), keeps one cached
snapshot, and pushes DELTAS to open pages over SSE when the indexer reports changes.

Pointers only: titles, types, domains, tags, modified time, Drive links, counts. Every value is passed through an allow-list and
`clean()` (the text is peer-authored) before it reaches a page; the page renders it with textContent only. Failures are short reason
codes (hub.console.brain.REASONS), never exception text.

Live updates: while at least one page is subscribed, a background task asks `graph_changes(since=cursor)` every POLL_S seconds. When
something was (re)indexed, or the visible totals changed (a removal), it takes a fresh snapshot, diffs it against the previous one
and publishes {nodes_added, nodes_changed, nodes_removed, edges_added, edges_removed, counts}. No page reload."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.console import brain, brain_tree
from hub.console.brain import BrainFetchError, _drive_link
from hub.console.text import clean

POLL_S = 20.0
SNAPSHOT_TTL_S = 30.0
SNAPSHOT_TIMEOUT_S = 25.0
CHANGES_TIMEOUT_S = 10.0
MAX_SUBSCRIBERS = 8
QUEUE_MAX = 20
ID_OK = re.compile(r"^[A-Za-z0-9_.:\- ]{1,200}$")  # drive ids, and stub:<normalised name>
Call = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


async def mcp_call(
    url: str, token: str, name: str, args: dict[str, Any], timeout_s: float
) -> dict[str, Any]:  # pragma: no cover - needs a live brain-mcp
    import httpx2
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"}, timeout=timeout_s)
    try:
        async with http, streamable_http_client(url, http_client=http) as (rd, wr):
            async with ClientSession(rd, wr) as s:
                await s.initialize()
                res = await s.call_tool(name, args)
                text = getattr(res.content[0], "text", "") if res.content else ""
                if res.is_error:
                    raise BrainFetchError("tool_error")
                return json.loads(text)
    except BrainFetchError:
        raise
    except Exception as e:
        n = type(e).__name__
        raise BrainFetchError(
            "unauthorized" if "401" in str(e) or "Unauthorized" in n else "unreachable"
        ) from None


async def default_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    url = brain.brain_url()
    if not brain._loopback_or_https(url):
        raise BrainFetchError("bad_url")
    try:
        token = await asyncio.to_thread(read_secret_file, brain.token_path())
    except SecretFileError:
        raise BrainFetchError("token_file") from None
    if not token:
        raise BrainFetchError("no_token")
    timeout = SNAPSHOT_TIMEOUT_S if name == "graph_snapshot" else CHANGES_TIMEOUT_S
    return await asyncio.wait_for(mcp_call(url, token, name, args, timeout), timeout + 2)


# ---------------------------------------------------------------- shaping (allow-list + clean)
def _node(n: dict[str, Any]) -> dict[str, Any] | None:
    nid = n.get("id")
    if not isinstance(nid, str) or not ID_OK.match(nid):
        return None
    tags = n.get("tags")
    mod = n.get("modified")
    fp, lvl = n.get("folder_path"), n.get("hub_level")
    return {
        "id": nid,
        "title": clean(n.get("title"), 120) or "(untitled)",
        "type": clean(n.get("type"), 30) or "note",
        "domain": clean(n.get("domain"), 60),
        "tags": [clean(t, 40) for t in tags[:12]] if isinstance(tags, list) else [],
        "folder_path": [clean(f, 60) for f in fp[:6]] if isinstance(fp, list) else [],
        "is_hub": bool(n.get("is_hub")),
        "hub_level": lvl if lvl in ("domain", "subdomain", "concept") else None,
        "modified": mod if isinstance(mod, str) and len(mod) <= 40 else None,
        "url": _drive_link(n.get("url")),
        "superseded": bool(n.get("superseded")),
    }


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def shape_graph(raw: dict[str, Any]) -> dict[str, Any]:
    """The tool result as the page's graph: nodes (notes + stubs flagged `stub`), edges, counts, truncation, cursor."""
    nodes: dict[str, dict[str, Any]] = {}
    for n in _list(raw.get("nodes")):
        if isinstance(n, dict) and (s := _node(n)):
            nodes[s["id"]] = s
    for st in _list(raw.get("stubs")):
        sid = st.get("id") if isinstance(st, dict) else None
        if isinstance(sid, str) and ID_OK.match(sid) and sid.startswith("stub:"):
            nodes[sid] = {
                "id": sid, "title": clean(st.get("title"), 80), "type": "unresolved", "domain": "", "tags": [],
                "modified": None, "url": None, "superseded": False, "stub": True,
                "referrers": int(st["referrers"]) if isinstance(st.get("referrers"), int) else 0,
            }  # fmt: skip
    edges: list[dict[str, Any]] = []
    for e in _list(raw.get("edges")):
        if not isinstance(e, dict):
            continue
        s, t, rel = e.get("s"), e.get("t"), e.get("rel")
        if s in nodes and t in nodes and isinstance(rel, str):
            item: dict[str, Any] = {"s": s, "t": t, "rel": clean(rel, 30)}
            if isinstance(e.get("kind"), str):
                item["kind"] = clean(e["kind"], 40)
            edges.append(item)
    node_list, edges = brain_tree.apply(
        list(nodes.values()), edges
    )  # domain -> subdomain hubs (real or virtual) and structural edges
    cnt_raw, trunc_raw = raw.get("counts"), raw.get("truncated")
    cnt: dict[str, Any] = cnt_raw if isinstance(cnt_raw, dict) else {}
    trunc: dict[str, Any] = trunc_raw if isinstance(trunc_raw, dict) else {}
    return {
        "nodes": node_list,
        "edges": edges,
        "counts": {k: int(cnt[k]) for k in ("notes", "edges", "stubs", "domains") if isinstance(cnt.get(k), int)},
        "truncated": {k: bool(trunc.get(k)) for k in ("nodes", "edges", "stubs")},
        "cursor": raw["cursor"] if isinstance(raw.get("cursor"), str) else None,
    }  # fmt: skip


def _edge_key(e: dict[str, Any]) -> tuple[str, str, str, str]:
    return (e["s"], e["t"], e["rel"], e.get("kind") or "")


def diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """What changed between two shaped graphs, for the page to animate."""
    o = {n["id"]: n for n in old["nodes"]}
    n_ = {n["id"]: n for n in new["nodes"]}
    added = [n_[i] for i in n_ if i not in o]
    removed = [i for i in o if i not in n_]
    changed = [n_[i] for i in n_ if i in o and n_[i] != o[i]]
    oe = {_edge_key(e): e for e in old["edges"]}
    ne = {_edge_key(e): e for e in new["edges"]}
    return {
        "nodes_added": added, "nodes_changed": changed, "nodes_removed": removed,
        "edges_added": [ne[k] for k in ne if k not in oe], "edges_removed": [oe[k] for k in oe if k not in ne],
        "counts": new["counts"], "truncated": new["truncated"],
    }  # fmt: skip


def is_empty(d: dict[str, Any]) -> bool:
    return not any(
        d[k]
        for k in ("nodes_added", "nodes_changed", "nodes_removed", "edges_added", "edges_removed")
    )


# ---------------------------------------------------------------- the feed
class GraphFeed:
    """One per app: the cached snapshot, the cursor, and the subscribers (open pages). `call(tool, args)` is injectable (tests)."""

    def __init__(
        self,
        call: Call | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_s: float = POLL_S,
    ) -> None:
        self._call = call or default_call
        self._clock, self.poll_s = clock, poll_s
        self.graph: dict[str, Any] | None = None
        self.totals: dict[str, int] | None = None
        self.cursor: str | None = None
        self.fetched_at = 0.0
        self.updated_ts: str | None = None
        self.reason: str | None = None
        self.subs: set[asyncio.Queue[dict[str, Any]]] = set()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self.version = 0

    # ---- snapshot
    async def snapshot(self, force: bool = False) -> dict[str, Any]:
        """{ok, reason, graph, age_s}: cached for SNAPSHOT_TTL_S (kept fresh by the poll loop while pages are open)."""
        async with self._lock:
            if (
                not force
                and self.graph is not None
                and self._clock() - self.fetched_at < SNAPSHOT_TTL_S
            ):
                return self._view()
            await self._refresh()
            return self._view()

    def _view(self) -> dict[str, Any]:
        return {
            "ok": self.graph is not None and self.reason is None, "reason": self.reason,
            "graph": self.graph, "age_s": int(self._clock() - self.fetched_at) if self.graph else None,
            "version": self.version,
        }  # fmt: skip

    async def _refresh(self) -> dict[str, Any] | None:
        """Fetch a fresh snapshot; returns the delta against the previous one (None when there was none or on failure)."""
        try:
            new = shape_graph(await self._call("graph_snapshot", {}))
        except BrainFetchError as e:
            self.reason = e.reason
            return None
        except TimeoutError:
            self.reason = "timeout"
            return None
        except Exception:  # never a traceback or exception text
            self.reason = "error"
            return None
        old, self.graph = self.graph, new
        self.cursor = new["cursor"]
        self.totals = {
            "notes": new["counts"].get("notes", 0),
            "edges": new["counts"].get("edges", 0),
            "stubs": new["counts"].get("stubs", 0),
        }
        self.fetched_at, self.reason = self._clock(), None
        self.version += 1
        return diff(old, new) if old is not None else None

    # ---- live updates
    async def poll_once(self) -> dict[str, Any] | None:
        """One check for changes; publishes and returns a delta when the graph differs, else None."""
        async with self._lock:
            if self.graph is None or self.cursor is None:
                await self._refresh()
                return None
            try:
                ch = await self._call("graph_changes", {"since": self.cursor, "limit": 1})
            except BrainFetchError as e:
                self.reason = e.reason
                return None
            except Exception:
                self.reason = "error"
                return None
            tot_raw = ch.get("totals")
            tot: dict[str, Any] = tot_raw if isinstance(tot_raw, dict) else {}
            same = {k: tot.get(k) for k in ("notes", "edges", "stubs")} == self.totals
            if same and not ch.get("changed"):
                self.reason = None
                return None
            delta = await self._refresh()
            if delta is None or is_empty(delta):
                return None
            self._publish({"event": "delta", **delta, "version": self.version})
            return delta

    def _publish(self, msg: dict[str, Any]) -> None:
        self.updated_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        msg = {**msg, "at": self.updated_ts}
        for q in list(self.subs):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()  # a slow page loses the oldest delta; it resyncs from the snapshot on `resync`
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait({"event": "resync"})
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(msg)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]] | None:
        if len(self.subs) >= MAX_SUBSCRIBERS:
            return None
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.subs.add(q)
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self.subs.discard(q)

    async def _run(self) -> None:
        try:
            while self.subs:
                await self.poll_once()
                await asyncio.sleep(self.poll_s)
        except asyncio.CancelledError:
            raise
        except Exception:  # the poll loop must never take the hub down
            self.reason = "error"


def feed_of(app_state: Any) -> GraphFeed:
    f = getattr(app_state, "console_brain_graph", None)
    if f is None:
        f = app_state.console_brain_graph = GraphFeed()
    return f

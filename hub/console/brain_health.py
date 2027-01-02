"""TASK-236: the Brain tab's health, findings, usage and eval views, read from brain-mcp over loopback with the brain SERVICE token
the hub already holds. Allow-listed into display values; note titles are untrusted text from Drive (cleaned, autoescaped, linked
only to Drive). A panel whose source is off says so."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.console import timefmt
from hub.console.brain import DRIVE_HOSTS
from hub.console.text import clean

TIMEOUT_S = 8.0
STATES = ("open", "dismissed", "resolved")
_NOTE_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")  # a Drive id
_FINDING = re.compile(r"^[0-9a-f]{24}$")
OFF = {
    "unconfigured": "The hub has no brain service token configured (HUB_BRAIN_SERVICE_TOKEN_FILE).",
    "off": "These views are off on brain-mcp (BRAIN_ADMIN_VIEWS=1 turns them on).",
    "unauthorized": "brain-mcp refused the hub's service token.",
    "unreachable": "brain-mcp did not answer.",
}


async def call(
    app_state: Any, method: str, path: str, **params: str
) -> tuple[dict[str, Any] | None, str]:
    """(answer, "") or (None, why in words)."""
    settings = app_state.settings
    url, token_file = settings.brain_mcp_url.rstrip("/"), settings.brain_service_token_file
    if not url or not token_file:
        return None, OFF["unconfigured"]
    client = getattr(app_state, "brain_admin_client", None)  # tests plug in an in-process brain
    try:
        token = read_secret_file(token_file)
        own = client or httpx.AsyncClient(timeout=TIMEOUT_S)
        try:
            r = await own.request(
                method, url + path, params=params, headers={"Authorization": f"Bearer {token}"}
            )
        finally:
            if client is None:
                await own.aclose()
    except SecretFileError:
        return None, OFF["unconfigured"]
    except Exception:
        return None, OFF["unreachable"]
    if r.status_code == 401:
        return None, OFF["unauthorized"]
    if r.status_code == 404 and method == "GET":
        return None, OFF["off"]
    if r.status_code != 200:
        return None, OFF["unreachable"]
    data = r.json()
    return (data, "") if isinstance(data, dict) else (None, OFF["unreachable"])


def _note(n: Any) -> dict[str, str]:
    n = n if isinstance(n, dict) else {}
    url = str(n.get("url") or "")
    u = urlsplit(url)
    ok = u.scheme == "https" and (u.hostname or "") in DRIVE_HOSTS and len(url) < 300
    return {"title": clean(n.get("title") or n.get("id") or "?", 90), "url": url if ok else ""}


def _when(v: Any) -> str:
    return timefmt.w12(v) or clean(v, 25)


def _day(v: Any) -> str:
    return clean(timefmt.d12(v), 25)


def _num(v: Any) -> Any:
    return v if isinstance(v, int | float) and not isinstance(v, bool) else None


def _counts(v: Any) -> list[tuple[str, Any]]:
    return [(clean(k, 40), _num(n)) for k, n in v.items()] if isinstance(v, dict) else []


def _off(part: Any) -> str:
    return clean(part["off"], 200) if isinstance(part, dict) and part.get("off") else ""


def shape_health(raw: dict[str, Any]) -> dict[str, Any]:
    g, ix, us, ev = (raw.get(k) or {} for k in ("graph", "index", "usage", "eval"))
    keys = ("notes", "links", "links_per_note", "orphan_pct", "dead_link_pct", "with_sources_pct")
    out: dict[str, Any] = {
        "graph": {k: _num(g.get(k)) for k in keys}
        | {"by_status": _counts(g.get("by_status")), "capped": bool(g.get("capped"))},
        "open_findings": None
        if raw.get("open_findings") is None
        else _counts(raw["open_findings"]),
        "index": {"off": _off(ix), **{k: _num(ix.get(k)) for k in ("tokens", "listed", "total")}},
    }
    out["usage"] = {
        "off": _off(us),
        "days": _num(us.get("days")),
        "follow": _num(us.get("search_then_read_rate")),
        "tools": [
            (clean(t, 40), _num(v.get("calls")), _num(v.get("p50")), _num(v.get("p95")))
            for t, v in (us.get("tokens_per_call") or {}).items()
        ],
        "agents": [
            (clean(a.get("agent"), 60), _num(a.get("retrieved")), _num(a.get("read")))
            for a in us.get("agents") or []
        ],
        "noisy": [
            {**_note(n), "retrieved": _num(n.get("retrieved"))} for n in us.get("noisy") or []
        ],
        "gate": [
            f"{_when(r.get('at'))} {clean(r.get('decision'), 20)}: {clean(r.get('reason'), 120)}"
            for r in us.get("gate") or []
            if isinstance(r, dict)
        ][:10],
    }
    at = _num(ev.get("at"))
    out["eval"] = {
        "off": _off(ev),
        "draft": bool(ev.get("draft")),
        "labels": clean(ev.get("labels"), 80),
        "at": timefmt.w12(datetime.fromtimestamp(at, UTC)) if at else "",
        "configs": [
            (
                clean(name, 20),
                _num(v.get("questions")),
                _num(v.get("ndcg")),
                _num(v.get("recall")),
                _num(v.get("tokens")),
            )
            for name, v in (ev.get("configs") or {}).items()
        ],
    }
    out["nightly"] = [  # TASK-239: totals only, newest first (per-domain numbers stay in the store)
        (
            clean(r.get("day"), 10),
            _num(r.get("notes")),
            _num(r.get("orphan_pct")),
            _num(r.get("dead_link_pct")),
            sum(n for _, n in _counts(r.get("open_findings")) if n is not None),
            _num(r.get("index_tokens_total")),
            _num(r.get("rebuild_differences")),
        )
        for r in (raw.get("nightly") or [])[:14]
        if isinstance(r, dict)
    ]
    return out


def shape_findings(raw: dict[str, Any]) -> dict[str, Any]:
    rows = [
        {
            "id": f["id"] if _FINDING.match(str(f.get("id"))) else "",
            "kind": clean(f.get("kind"), 40),
            "state": clean(f.get("state"), 12),
            "since": _day(f.get("first_seen")),
            "notes": [_note(n) for n in f.get("notes") or []],
        }
        for f in raw.get("findings") or []
        if isinstance(f, dict)
    ]
    return {
        "off": _off(raw),
        "rows": rows,
        "kinds": [k for k, _ in _counts(raw.get("open_by_kind"))],
    }


def shape_proposals(raw: dict[str, Any], labels: dict[str, str]) -> dict[str, Any]:
    """`labels`: agent id -> how Ayman sees it (display name plus verified id)."""
    rows = []
    for p in raw.get("proposals") or []:
        if not isinstance(p, dict):
            continue
        author = str(p.get("author") or "")
        rows.append(
            {
                "id": p["id"] if _FINDING.match(str(p.get("id"))) else "",
                "title": clean(p.get("title") or "?", 90),
                "op": clean(p.get("op"), 20),
                "author": labels.get(author) or clean(author, 60),
                "state": clean(p.get("state"), 12),
                "reason": clean(p.get("reason"), 160),
                "since": _day(p.get("at")),
                "accepted": bool(p.get("accepted_by_owner")),
            }
        )
    return {"rows": rows, "counts": _counts(raw.get("counts"))}


def valid_note(note_id: str) -> bool:
    return bool(_NOTE_ID.fullmatch(note_id))


def valid_finding(finding_id: str) -> bool:
    return bool(_FINDING.match(finding_id))

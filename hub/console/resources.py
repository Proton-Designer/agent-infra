"""RM-1b view model for the resource panel on the Agents page. The resource manager's picture arrives in the machine's health
report; all its strings go through reveal(). Nothing here calls a machine calm without a fresh reading that says so."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from hub.console import timefmt
from hub.console.text import reveal
from hub.db.conn import Database
from hub.machines import service
from hub.teams import sleep

STALE_S = 180  # older than this and the panel says "not known since ..."
MAX_ROWS = 8
NOT_KNOWN = "not known"
LABELS = {
    "memory": "Memory",
    "disk": "Disk",
    "cpu": "CPU",
    "gpu": "Graphics and AI chip",
    "procs": "Programs",
    "files": "Open files",
    "network": "Network",
    "heat": "Heat and power",
    "screen": "Screen, browser and Messages",
    "plan": "Claude plan",
    "docker": "Docker memory",
}
MUST_READ = ("memory", "disk")  # without these two, "calm" is not something anybody can say


def size(b: int | None) -> str:
    if b is None:
        return NOT_KNOWN
    if b >= 1024**3:
        return f"{b / 1024**3:.1f}".removesuffix(".0") + " GB"
    return f"{round(b / 1024**2)} MB"


def span(s: int) -> str:
    if s >= 2 * 86400:
        return f"{s // 86400} days"
    if s >= 3600:
        return f"{s // 3600} h"
    return f"{max(1, s // 60)} min"


def _when(iso: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else None


def _reading(key: str, r: dict[str, Any]) -> dict[str, Any]:
    text = reveal(r.get("text"))
    if not text and r.get("unit") == "bytes" and r.get("free") is not None:
        text = f"{size(r['free'])} free"
    pct = r.get("used_pct")
    if not text and pct is not None:
        text = f"{pct:.0f}% used"
    forecast = reveal(r.get("forecast"))
    if forecast == "no forecast":  # said under every bar it would only be noise
        forecast = ""
    if r.get("out_in_s") is not None:
        forecast = f"runs out in about {span(r['out_in_s'])}"
    return {
        "key": key,
        "label": LABELS[key],
        "known": bool(text) and text != NOT_KNOWN,
        "text": text or NOT_KNOWN,
        "forecast": forecast,
        "pct": pct,
    }


def _leftovers(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Seven programs left behind the same way are one line with a count: the sizes added, the oldest age."""
    same: dict[tuple[str, str, bool, str], list[dict[str, Any]]] = {}
    for x in found:
        key = (
            x["what"],
            x.get("owner") or "unknown",
            x.get("would") == "close",
            x.get("why") or "",
        )
        same.setdefault(key, []).append(x)
    out = []
    for (what, owner, close, why), group in same.items():
        sizes = [x["bytes"] for x in group if x.get("bytes") is not None]
        ages = [x["age_s"] for x in group if x.get("age_s") is not None]
        out.append(
            {
                "what": reveal(what),
                "count": len(group),
                "owner": reveal(owner),
                "size": size(sum(sizes) if sizes else None),
                "age": span(max(ages)) if ages else "",
                "would": "would close" if close else "listed only",
                "why": reveal(why),
            }
        )
    return out


def _level(res: dict[str, Any], readings: list[dict[str, Any]]) -> tuple[str, str, str]:
    """(name, why, since)"""
    level = res.get("level") or {}
    name, why = level.get("name"), reveal(level.get("why"))
    since = level.get("since") or ""  # the template formats every time
    unread = [r["label"] for r in readings if r["key"] in MUST_READ and not r["known"]]
    if name == "calm" and unread:
        return NOT_KNOWN, f"{' and '.join(unread)} could not be read.", ""
    if not name:
        return NOT_KNOWN, why or "The level could not be worked out.", ""
    return name, why, since


def _pause(said: dict[str, Any] | None, order: dict[str, Any] | None) -> dict[str, Any]:
    """RM-7: what the machine's file says (`said`, None when not known now) and an order it has not confirmed. `button` is the
    way back from the newest of the two."""
    on = bool(said and said["paused"])
    asked = None
    if order:
        pressed, changed = _when(order["at"]), _when(said.get("at")) if said else None
        if not said or (order["paused"] != on and pressed and (not changed or pressed > changed)):
            asked = "pause" if order["paused"] else "resume"
    return {
        "on": on,
        "since": said.get("at") if said and on else None,
        "by": reveal(said.get("by")) if said and on else "",
        "asked": asked,
        "asked_at": order["at"] if order and asked else None,
        "button": "resume" if (asked == "pause" or (on and asked is None)) else "pause",
    }


def panel(
    host: str,
    name: str,
    res: dict[str, Any] | None,
    at: datetime,
    sleepers: list[dict[str, Any]] | None = None,
    order: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "host": host,
        "name": name,
        "level": NOT_KNOWN,
        "fresh": False,
        "pause": _pause(None, order),
    }
    read = _when(res.get("at")) if res else None
    if not res or not read:
        return out | {"why": "The resource manager has not reported yet."}
    if abs((at - read).total_seconds()) > STALE_S:
        return out | {
            "level": f"{NOT_KNOWN} since {timefmt.w12(res['at'])}",
            "why": "Nothing newer has arrived from the resource manager.",
        }
    got = res.get("resources") or {}
    readings = [_reading(k, got.get(k) or {}) for k in LABELS]
    level, why, since = _level(res, readings)
    owners = sorted(res.get("owners") or [], key=lambda o: o.get("bytes") or 0, reverse=True)
    summed = [o for o in owners if o.get("kind") == "other"]  # the manager's own "others" row
    owners = [o for o in owners if o.get("kind") != "other"]
    top, rest = owners[:MAX_ROWS], owners[MAX_ROWS:]
    top += [
        o for o in rest if o["owner"] == "unknown"
    ]  # "unknown" is its own state: never summed away
    rest = [o for o in rest if o["owner"] != "unknown"] + summed
    zone = ZoneInfo(timefmt.zone_name())
    today = at.astimezone(zone).date()
    did = [
        {
            "at": d.get("at"),
            "what": reveal(d["what"]),
            "freed": size(d["freed"]) if d.get("freed") else "",
            "practice": d.get("practice", True),
        }
        for d in reversed(res.get("did") or [])
        if (w := _when(d.get("at"))) and w.astimezone(zone).date() == today
    ]
    own = res.get("self") or {}
    cost = []
    if own.get("bytes") is not None:
        cost.append(f"{size(own['bytes'])} of memory")
    if own.get("cpu_pct") is not None:
        cost.append(f"{own['cpu_pct']:g}% of one core")
    here = {m.get("agent") for m in res.get("members") or []}  # this machine's members only
    return out | {
        "would_sleep": [
            {
                "agent": x["agent_id"],
                "quiet": span(x["quiet_s"]) if x["quiet_s"] is not None else "",
            }
            for x in sleepers or []
            if x["agent_id"] in here
        ],
        "fresh": True,
        "pause": _pause(res.get("pause"), order),
        "acting": ", ".join(reveal(k) for k in res.get("on") or []),
        "level": level,
        "why": why,
        "since": since,
        "practice": res.get("mode") == "practice",
        "read_at": res["at"],
        "readings": readings,
        "owners": [
            {
                "owner": reveal(o["owner"]),
                "size": size(o.get("bytes")),
                "procs": o.get("procs"),
                "idle": f"idle {span(o['idle_s'])}" if (o.get("idle_s") or 0) >= 60 else "",
            }
            for o in top
        ],
        "more": bool(rest),
        "more_size": size(sum(o.get("bytes") or 0 for o in rest)),
        "leftovers": _leftovers(res.get("leftovers") or []),
        "did": did,
        "cost": " and ".join(cost),
    }


async def panels(db: Database) -> list[dict[str, Any]]:
    """The hub's own machine always, and any other that has sent a picture."""
    at = datetime.now(UTC)
    sleepers = await sleep.would_now(db, at)
    return [
        panel(m["host"], m["name"], res, at, sleepers, await service.pause_order(db, m["host"]))
        for m in await service.list_machines(db, at)
        if (res := m["metrics"].get("resources")) or m["host"] == service.OWN
    ]

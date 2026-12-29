"""TASK-203 view model for the MACHINES rows of the left menu and their popover. All strings from a report go through reveal()."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from hub.console import timefmt
from hub.console.text import reveal
from hub.db.conn import Database
from hub.machines import service

GIB = 1024**3
PRESSURE = {1: "Normal", 2: "High", 4: "Critical"}


def gb(b: int | None, digits: int = 1) -> str:
    return "?" if b is None else f"{b / GIB:.{digits}f}".removesuffix(".0")


def uptime(s: int | None) -> str:
    if s is None:
        return ""
    d, rest = divmod(s, 86400)
    h, rest = divmod(rest, 3600)
    return f"{d} d {h} h" if d else f"{h} h {rest // 60} m" if h else f"{rest // 60} m"


def _ago(iso: str | None, at: datetime) -> str:
    if not iso:
        return ""
    try:
        s = int((at - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds())
    except ValueError:
        return ""
    return (
        f"{s // 86400} d ago"
        if s >= 86400
        else f"{s // 3600} h ago"
        if s >= 3600
        else f"{max(1, s // 60)} min ago"
    )


def _agents(m: dict[str, Any]) -> str:
    """Who is live there: "1 session" when they are all Claude Code sessions, else "2 agents"."""
    n = m["live"]
    word = "session" if m["sessions"] == n else "agent"
    return f"{n} {word}{'' if n == 1 else 's'}"


def _pill(m: dict[str, Any], x: dict[str, Any], at: datetime) -> str:
    if m["state"] == "online":
        up = uptime(x.get("uptime_s"))
        return f"Online · up {up}" if up else "Online"
    if m["state"] == "client":  # connected through its agents; nothing reports its memory
        how = "supervisor not reporting" if m["last_report_at"] else "client only"
        return f"Connected · {how} · {_agents(m)}"
    if m["state"] == "offline" and not m["always_on"]:  # expected: a laptop sleeps
        return f"Asleep or away since {timefmt.w12(m['last_seen_at'])}"
    return (
        f"Offline · last seen {_ago(m['last_seen_at'], at)}"
        if m["state"] == "offline"
        else "Not connected"
    )


def view(m: dict[str, Any], at: datetime) -> dict[str, Any]:
    x = m["metrics"]
    mem, total = x.get("memory") or {}, x.get("mem_total")
    used = sum(mem.get(k, 0) for k in ("apps", "wired", "compressed")) if mem else None

    def pct(v: int) -> float:
        return round(max(0.0, min(100.0, 100 * v / total)), 1) if total else 0.0

    segments, x0 = [], 0.0
    for key, label in (
        ("apps", "apps"),
        ("wired", "system"),
        ("compressed", "compressed"),
        ("cache", "cache"),
    ):
        if key in mem:
            w = min(pct(mem[key]), round(100 - x0, 1))
            segments.append(
                {
                    "key": key,
                    "label": label,
                    "gb": gb(mem[key]),
                    "x": round(x0, 1),
                    "w": max(0.0, w),
                }
            )
            x0 += max(0.0, w)
    level = x.get("pressure")
    swap, disk, load = x.get("swap") or {}, x.get("disk") or {}, x.get("load") or []
    online = m["state"] == "online"
    return {
        "host": m["host"],
        "name": reveal(m["name"]),
        "state": m["state"],
        "online": online,
        "sleeps": m["state"] == "offline" and not m["always_on"],
        "has_memory": bool(mem),
        "note": (
            "Client only: no supervisor reports memory or CPU from this machine."
            if m["state"] == "client" and not m["last_report_at"]
            else "Its supervisor is not reporting."
            if m["state"] == "client"
            else "This machine may sleep: nothing is wrong. Its agents read their messages when it is back."
            if m["state"] == "offline" and not m["always_on"]
            else "Nothing is reporting from this machine."
        ),
        "used": gb(used),
        "total": gb(total, 0),
        "used_pct": pct(used) if used is not None else 0.0,
        "pressure": level if level in PRESSURE else 1,
        "pressure_label": PRESSURE.get(level, "Unknown"),
        "pill": _pill(m, x, at),
        "chip": " · ".join(
            reveal(str(v))
            for v in (
                x.get("chip"),
                f"{x['cores']} cores" if x.get("cores") else None,
                f"{gb(total, 0)} GB" if total else None,
                x.get("os"),
                x.get("power"),
            )
            if v
        ),
        "segments": segments,
        "swap": f"{gb(swap.get('used'))} / {gb(swap.get('total'))} GB" if swap else "?",
        "cpu": " · ".join(
            p
            for p in (
                f"{x['cpu_pct']}%" if x.get("cpu_pct") is not None else None,
                f"load {load[0]}" if load else None,
            )
            if p
        )
        or "?",
        "disk": f"{disk['free'] / 1e9:.0f} / {disk['total'] / 1e9:.0f} GB"
        if disk.get("total")
        else "?",
        "sessions": _agents(m)
        if m["state"] == "client"
        else f"{m['sessions']} session{'s' if m['sessions'] != 1 else ''}",
        "alert": reveal(str(x["alert"])) if x.get("alert") else "",
        "top": [
            {"name": reveal(t["name"]), "gb": f"{t['bytes'] / GIB:.2f}"} for t in x.get("top") or []
        ],
    }


async def rows(db: Database) -> list[dict[str, Any]]:
    at = datetime.now(UTC)
    return [view(m, at) for m in await service.list_machines(db, at)]

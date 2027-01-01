"""SIGNIN-FROM-HUB: the "Claude accounts" block (Settings, System) and what Home says when a login is due. Read from the
machines' health reports; the attempt in progress comes from memory (hub/claude_signin.py)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import Request

from hub import claude_signin as signin
from hub.auth.deps import get_db
from hub.console import timefmt
from hub.db.conn import Database
from hub.machines import service as machines
from hub.teams import common as cm


def _day(v: str) -> str:
    local = timefmt._parse(v)  # noqa: SLF001  the console's zone
    return timefmt.md12(local.date().isoformat()) if local else ""


def _says(a: dict[str, Any], now: datetime) -> tuple[str, str]:
    if not a["signed_in"]:
        return "Not signed in. Nothing can run on it until you sign in.", "err"
    first, last = a.get("first_end"), a.get("last_end")
    if not (first and last):
        return "Signed in.", ""
    if datetime.fromisoformat(first.replace("Z", "+00:00")) <= now:
        return f"Signed in, but it can end at any time now (by {_day(last)}).", "warn-text"
    tone = "warn-text" if signin.due(a, now) else ""
    return f"Signed in. It ends between {_day(first)} and {_day(last)}.", tone


async def accounts(db: Database, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every account of every machine that reports one."""
    now = now or datetime.now(UTC)
    names = dict(machines.KNOWN)
    out = []
    for m in await db.fetchall("SELECT host, last_report_at, metrics FROM machines ORDER BY host"):
        age = (now - datetime.fromisoformat(m["last_report_at"].replace("Z", "+00:00"))).total_seconds()  # fmt: skip
        for a in cm.loads(m["metrics"], {}).get("accounts") or []:
            says, tone = _says(a, now)
            out.append(
                {
                    "host": m["host"],
                    "machine": names.get(m["host"], m["host"]),
                    "label": a["account"],
                    "name": a["name"],
                    "says": says,
                    "tone": tone,
                    "due": signin.due(a, now),
                    "signed_in": a["signed_in"],
                    "here": age <= machines.OFFLINE_S,
                }
            )
    return out


def _just_done(attempts: Any, row: dict[str, Any]) -> bool:
    """He has just signed it in: the machine's next report is not here yet, and what the last one said is old."""
    a = attempts.get(row["host"], row["label"]) if attempts else None
    return a is not None and a.state == "done"


def with_attempt(request: Request, row: dict[str, Any]) -> dict[str, Any]:
    signins = request.app.state.signins
    a = signins.get(row["host"], row["label"])
    due = row["due"] and not _just_done(signins, row)
    return {**row, "due": due, "attempt": a, "signed_to": _day(a.until) if a and a.until else ""}


async def waiting(
    db: Database, app_state: Any, now: datetime | None = None
) -> list[dict[str, Any]]:
    """The accounts that are in "Needs you": signed out, or due."""
    attempts = getattr(app_state, "signins", None)
    return [r for r in await accounts(db, now) if r["due"] and not _just_done(attempts, r)]


async def rows(request: Request) -> list[dict[str, Any]]:
    return [with_attempt(request, r) for r in await accounts(get_db(request))]

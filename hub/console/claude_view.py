"""SIGNIN-FROM-HUB: the "Claude accounts" block (Settings, System) and what Home says when a login is due. Read from the
machines' health reports; the attempt in progress comes from memory (hub/claude_signin.py)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request

from hub import claude_signin as signin
from hub.auth.deps import get_db
from hub.console import timefmt
from hub.db.conn import Database
from hub.delivery import signed_out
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
                    "reported": m["last_report_at"],
                }
            )
    return out


def _at(v: str) -> datetime:
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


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


LIST_AGE = timedelta(seconds=330)  # how old a machine's list of accounts can be when it reports it


async def told(
    db: Database, app_state: Any, owner: str, now: datetime, *, shown: bool
) -> list[int]:
    """The unread messages to him about an account that need no item of their own: its row says it (`shown`: this page has the
    rows), or the account is signed in by now. They stay unread in Chat. One that names an agent is about that agent and stays."""
    said = await db.fetchall(
        "SELECT m.seq, m.created_at, json_extract(m.data,'$.host') AS host, json_extract(m.data,'$.account') AS label"
        " FROM members mb JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
        " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.sender_id != mb.agent_id"
        " WHERE mb.agent_id=? AND json_extract(m.data,'$.kind')='claude_signin' AND json_extract(m.data,'$.agent') IS NULL",
        (owner,),
    )
    if not said:
        return []
    attempts = getattr(app_state, "signins", None)
    known = {(a["host"], a["label"]): a for a in await accounts(db, now)}
    out = []
    for m in said:
        a = known.get((m["host"], m["label"]))
        if a is None:
            continue
        if a["due"] and not _just_done(attempts, a):
            settled = shown
        else:  # a list from before the message does not say that it is over
            settled = _just_done(attempts, a) or _at(a["reported"]) - _at(m["created_at"]) > LIST_AGE  # fmt: skip
        if settled:
            out.append(m["seq"])
    return out


async def teams_out(
    db: Database, app_state: Any, now: datetime, only: str | None = None
) -> dict[str, str]:
    """The running teams that cannot work for want of a sign-in: "all" (the account the team runs on is signed out) or "some" (the
    last turn of a member failed on it). Which account a session of an adopted team uses is not known here."""
    attempts = getattr(app_state, "signins", None)
    gone = {
        (a["host"], a["label"])
        for a in await accounts(db, now)
        if not a["signed_in"] and not _just_done(attempts, a)
    }
    marked = await signed_out.marked(db, now.timestamp())
    if not gone and not marked:  # nearly always
        return {}
    out = {}
    for t in await db.fetchall(
        "SELECT id, host, mode, policies FROM teams WHERE status='running' AND (? IS NULL OR id=?)",
        (only, only),
    ):
        label = str(cm.loads(t["policies"], {}).get("claude_account") or "main")
        if t["mode"] != "adopted" and (t["host"], label) in gone:
            out[t["id"]] = "all"
            continue
        members = await db.fetchall(
            "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL", (t["id"],)
        )
        if any(m["agent_id"] in marked for m in members):
            out[t["id"]] = "some"
    return out


async def rows(request: Request) -> list[dict[str, Any]]:
    return [with_attempt(request, r) for r in await accounts(get_db(request))]

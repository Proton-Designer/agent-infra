"""What the router is told about each team and agent (item 11). Their own sentence of purpose when they have one; else one made from
what is already written (a team: its projects and roles; an agent: its card or its projects), marked "suggested" until Ayman writes
his own where Haiku's rules stand. Nobody is asked for it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.messages import system_posts
from hub.rooms.errors import HubError
from hub.teams import assignable
from hub.teams import service as teams

MAX = 300  # of a sentence Haiku reads; the page always shows an own sentence whole
LONG = 2000  # what Ayman may write, as long as a team's purpose may be
NAMED = 3  # projects or roles named in a suggestion


@dataclass(frozen=True)
class About:
    key: str  # team:<id> or agent:<id>
    name: str
    text: str
    suggested: bool


async def _titles(db: Database, sql: str, who: str) -> list[str]:
    return [r["t"] for r in await db.fetchall(sql, (who,))][:NAMED]


def _card(raw: str | None) -> str:
    try:
        got = json.loads(raw) if raw else {}
    except ValueError:
        return ""
    return str(got.get("description") or "") if isinstance(got, dict) else ""


async def _of_team(db: Database, team_id: str) -> str:
    projects = await _titles(db, "SELECT title AS t FROM goals WHERE team_id=? AND status='active' AND archived_at IS NULL ORDER BY updated_at DESC", team_id)  # fmt: skip
    roles = await _titles(db, "SELECT DISTINCT role_title AS t FROM team_members WHERE team_id=? AND removed_at IS NULL AND role_key!='lead'", team_id)  # fmt: skip
    parts = [f"works on {', '.join(projects)}" if projects else "", f"has {', '.join(roles)}" if roles else ""]  # fmt: skip
    return "; ".join(p for p in parts if p)


async def teams_about(db: Database) -> list[About]:
    out = []
    for r in await db.fetchall(
        "SELECT id, name, purpose FROM teams WHERE status!='archived' ORDER BY name"
    ):
        own = (r["purpose"] or "").strip()
        text = own or await _of_team(db, r["id"])
        out.append(About(f"team:{r['id']}", r["name"], text, not own))
    return out


async def agents_about(db: Database) -> list[About]:
    """Agents that work by themselves: in no team, and able to take work."""
    out = []
    for r in await db.fetchall(
        f"SELECT {assignable.COLUMNS}, a.agent_card, a.purpose FROM agents a WHERE NOT EXISTS (SELECT 1 FROM team_members m"  # noqa: S608
        " JOIN teams t ON t.id=m.team_id WHERE m.agent_id=a.id AND m.removed_at IS NULL AND t.status!='archived')"
        " ORDER BY a.id"
    ):
        if not assignable.assignable_agent(dict(r), False):
            continue
        own = (r["purpose"] or "").strip() or _card(r["agent_card"]).strip()
        text = own
        if not text:
            projects = await _titles(db, "SELECT g.title AS t FROM goal_assignees a JOIN goals g ON g.id=a.goal_id WHERE a.agent_id=? AND g.status='active'", r["id"])  # fmt: skip
            text = f"works on {', '.join(projects)}" if projects else ""
        out.append(About(f"agent:{r['id']}", r["id"], text, not own))
    return out


def said(a: About) -> str:
    """As the router reads it."""
    if not a.suggested or not a.text:
        return a.text[:MAX]
    return f"Suggested: {a.text[:MAX]}."


def _words(text: str) -> str:
    return "".join(text.split())  # a browser drops the line breaks of what it shows in one line


async def set_purpose(
    db: Database, state: Any, ctx: AuthContext, key: str, text: str, was: str | None = None
) -> None:
    """Ayman's own sentence; empty: back to the suggested one. What he was shown (`was`), saved as it is, writes nothing: a
    suggestion goes on following the projects, and an old page does not undo a newer sentence."""
    if ctx.agent_id != system_posts.OWNER or ctx.kind != "human":
        raise HubError(403, "only Ayman can do this")
    kind, _, who = key.partition(":")
    known = [*await teams_about(db), *await agents_about(db)]
    now = next((a.text for a in known if a.key == key), None)
    if any(x is not None and _words(x) == _words(text) for x in (was, now)):
        return
    text = " ".join(text.split())
    if len(text) > LONG:
        raise HubError(422, f"at most {LONG} characters")
    if kind == "team":
        await teams.update_team(db, state, ctx, who, purpose=text)
        return
    async with db.write() as c:
        cur = await c.execute("UPDATE agents SET purpose=? WHERE id=? AND revoked_at IS NULL", (text or None, who))  # fmt: skip
        if kind != "agent" or cur.rowcount != 1:
            raise HubError(404, "no such agent")
        await audit(c, ctx.agent_id, "scratch.purpose", who)

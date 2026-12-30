"""What a question to Ayman brings with it (docs/board/DESIGN-B.md, 3): points, what each choice does, what to look at, links.

All of it is the asking agent's own text: data, kept plain and capped, escaped by the template and shown as said by that agent.
Which project a question belongs to and who works on it never come from the asker's words: from the hub's records."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.limits import get_limits
from hub.projects import service
from hub.rooms.errors import HubError
from hub.trust import service as trust

KINDS = ("decide", "answer", "review", "do")
MAX_POINTS, MAX_POINT, MAX_EFFECT, MAX_OTHERWISE = 6, 200, 140, 200
MAX_LOOK, MAX_STEPS, MAX_LINKS, MAX_LINK = 6, 10, 6, 500
MAX_REPLY = 2000


@dataclass(frozen=True)
class AskDetails:
    kind: str = ""
    points: tuple[str, ...] = ()
    effects: tuple[str, ...] = ()
    otherwise: str = ""
    look: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    by: str = ""  # the agent that said all this


def _text(value: Any, what: str, n: int) -> str:
    if not isinstance(value, str):
        raise HubError(422, f"{what} must be text")
    out = service.domains.cleaned(value)
    if len(out) > n:
        raise HubError(422, f"{what}: at most {n} characters each")
    return out


def _lines(value: Any, what: str, count: int, n: int) -> list[str]:
    if not isinstance(value, list | tuple):
        raise HubError(422, f"{what} must be a list")
    if len(value) > count:
        raise HubError(422, f"{what}: at most {count}")
    return [t for v in value if (t := _text(v, what, n))]


def _link(url: Any) -> str:
    """https, or a page of this console. Nothing else becomes something he can tap."""
    bad = HubError(422, "links: https addresses, or paths under /dashboard/")
    if not isinstance(url, str) or not 0 < len(url) <= MAX_LINK:
        raise bad
    if service.domains.cleaned(url) != url or " " in url or "\\" in url:
        raise bad
    try:
        parts = urlsplit(url)
        _ = parts.port  # a port that is no number raises
    except ValueError:
        raise bad from None
    if url.startswith("/dashboard/"):
        plain = unquote(parts.path)
        if parts.netloc or parts.scheme or "/../" in f"{plain}/" or "\\" in plain or "//" in plain:
            raise bad
        return url
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise bad
    return url


def check(
    options: Sequence[str],
    *,
    points: Any = (),
    effects: Any = (),
    otherwise: Any = "",
    look: Any = (),
    steps: Any = (),
    links: Any = (),
    kind: Any = "",
) -> dict[str, Any]:
    """Validated and cleaned, as it is stored. Ask before the question is made, so that a refusal leaves nothing behind."""
    if kind not in ("", *KINDS):
        raise HubError(422, f"kind: one of {', '.join(KINDS)}")
    if not isinstance(effects, list | tuple) or len(effects) not in (0, len(options)):
        raise HubError(422, "effects: one for each option, in the same order, or none")
    if not isinstance(links, list | tuple) or len(links) > MAX_LINKS:
        raise HubError(422, f"links: a list of at most {MAX_LINKS}")
    return {
        "kind": kind or "decide",
        "points": _lines(points, "points", MAX_POINTS, MAX_POINT),
        "effects": [_text(e, "effects", MAX_EFFECT) for e in effects],  # kept in step with options
        "look": _lines(look, "look", MAX_LOOK, MAX_POINT),
        "steps": _lines(steps, "steps", MAX_STEPS, MAX_POINT),
        "links": [_link(u) for u in links],
        "otherwise": _text(otherwise, "otherwise", MAX_OTHERWISE),
    }


async def save(
    db: Database,
    ask_id: str,
    *,
    points: Any = (),
    effects: Any = (),
    otherwise: Any = "",
    look: Any = (),
    steps: Any = (),
    links: Any = (),
    kind: Any = "",
) -> None:
    """Once per question: what he was shown does not change afterwards."""
    async with db.write() as c:
        async with c.execute("SELECT options FROM owner_asks WHERE id=?", (ask_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise HubError(404, "no such question")
        got = check(
            json.loads(row["options"]), points=points, effects=effects, otherwise=otherwise, look=look,
            steps=steps, links=links, kind=kind,
        )  # fmt: skip
        await c.execute(
            "INSERT OR IGNORE INTO ask_details(ask_id, kind, points, effects, look, steps, links, otherwise)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                ask_id,
                got["kind"],
                *(json.dumps(got[k]) for k in ("points", "effects", "look", "steps", "links")),
                got["otherwise"],
            ),
        )


async def details(db: Database, ask_id: str) -> AskDetails:
    """Empty for a question without them."""
    row = await db.fetchone(
        "SELECT d.*, o.asker_id FROM owner_asks o LEFT JOIN ask_details d ON d.ask_id=o.id WHERE o.id=?",
        (ask_id,),
    )
    if row is None or row["kind"] is None:
        return AskDetails(by=row["asker_id"] if row else "")
    return AskDetails(
        kind=row["kind"],
        otherwise=row["otherwise"],
        by=row["asker_id"],
        **{k: tuple(json.loads(row[k])) for k in ("points", "effects", "look", "steps", "links")},
    )


async def project_of(db: Database, ask_id: str) -> service.Project | None:
    """The project of the card that waits for this answer; else the asker's one open project, if it has exactly one."""
    card = await db.fetchone(
        "SELECT t.goal_id FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id"
        " WHERE b.until_kind='ask' AND b.until_id=? AND t.goal_id IS NOT NULL LIMIT 1",
        (ask_id,),
    )
    if card:
        return await service.get(db, card["goal_id"])
    ask = await db.fetchone("SELECT asker_id FROM owner_asks WHERE id=?", (ask_id,))
    if ask is None:
        return None
    teams = {
        r["team_id"]
        for r in await db.fetchall(
            "SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL",
            (ask["asker_id"],),
        )
    }
    its = [
        p
        for p in await service.list_projects(db, limit=1000)
        if any(
            (o.kind == "agent" and o.id == ask["asker_id"]) or (o.kind == "team" and o.id in teams)
            for o in p.owners
        )
    ]
    return its[0] if len(its) == 1 else None


async def reply(db: Database, state: Any, ctx: AuthContext, ask_id: str, text: str) -> None:
    """A free answer: his own message to the asker, naming the question, which stays open."""
    from hub.messages import service as messages

    if not trust.is_owner(ctx):
        await trust.refuse(db, ctx, "board.ask.reply", ask_id)
    said = service._block(text)  # noqa: SLF001
    if not said:
        raise HubError(422, "write your answer")
    if len(said) > MAX_REPLY:
        raise HubError(422, f"your answer has at most {MAX_REPLY} characters")
    ask = await db.fetchone(
        "SELECT asker_id, answered_at, reply_message_id, deadline FROM owner_asks WHERE id=?",
        (ask_id,),
    )
    if ask is None:
        raise HubError(404, "that question is no longer there")
    if ask["reply_message_id"] == "hook":
        raise HubError(409, "a permission question takes one of its buttons only")
    if ask["answered_at"] or ask["deadline"] <= service._iso(datetime.now(UTC)):  # noqa: SLF001
        raise HubError(409, "already answered, or its default has applied")
    gone = await db.fetchone(
        "SELECT 1 FROM agents WHERE id=? AND (revoked_at IS NOT NULL OR (expires_at IS NOT NULL AND expires_at <= ?))",
        (ask["asker_id"], service._iso(datetime.now(UTC))),  # noqa: SLF001
    )
    if gone:
        raise HubError(409, "the one who asked is gone")
    sent = await messages.send_dm(
        db,
        ctx,
        ask["asker_id"],
        f"About your question (ask {ask_id}), which stays open:\n{said}",
        data={"ask_id": ask_id},
        limits=get_limits(state),
    )
    await messages.notify_committed(state, db, sent, ctx.agent_id)

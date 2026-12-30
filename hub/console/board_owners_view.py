"""What the Owners tab shows (hub/console/board_owners_router.py), and what the three tabs of the new Board share: the tab bar's
context (`tabs`) and the owner menu's (`menu`, drawn by templates/console/_owner_menu.html).

Names of domains, categories and teams are his or an agent's words: shown on one line with hidden characters made visible, and
always escaped by the template."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from hub.board import Board
from hub.console.text import clean
from hub.domains import service as domains
from hub.domains.service import Owner
from hub.trust import service as trust

EFFECT_WORDS = {
    "night": "Alert me, even at night", "now": "Alert me right away", "board": "Put it on Home",
    "digest": "Save it for the summary",
}  # fmt: skip
CLASH_WORDS = {"first": "First one you start", "ask": "Ask me who takes it"}
GONE = "gone"


async def tabs(board: Board, now: datetime, tab: str) -> dict[str, Any]:
    """What `_board_tabs.html` needs. `tab`: owners | trial | settings."""
    status = await board.sender.status(now)
    return {"tab": tab, "alerts_on": "stopped by ayman" not in status["why"]}


def key_of(o: Owner | domains.Choice) -> str:
    """How an owner is written in a form."""
    return f"{o.kind}:{o.id}"


def parse_owner(text: str) -> Owner | None:
    kind, _, ident = text.partition(":")
    if kind == "agent" and ident:
        return Owner("agent", ident)
    if kind == "team" and ident:
        return Owner("team", ident)
    return Owner("me", ident) if kind == "me" and ident else None


def names(owners: Sequence[Owner], choices: Sequence[domains.Choice]) -> list[str]:
    of = {key_of(c): clean(c.name, 60) for c in choices}
    return [of.get(key_of(o)) or f"{clean(o.id, 40)} ({GONE})" for o in owners]


def sections(
    choices: Sequence[domains.Choice], ticked: Sequence[str] = (), extra: Sequence[Owner] = ()
) -> list[dict[str, Any]]:
    """Who a picker offers, the same for the owner menu and New project: You, what is ticked, the teams, then the agents team
    by team. Rows are (key, name, able); `able` False is shown greyed. A service or a test identity only while it is ticked."""
    by_key = {key_of(c): c for c in choices}
    keys = [k for k, c in by_key.items() if c.listed or k in ticked] + [key_of(o) for o in extra]
    words_of = dict(zip(keys, names([o for o in map(parse_owner, keys) if o], choices), strict=True))  # fmt: skip
    mine = [k for k in keys if k.startswith("me:")]
    chosen = [k for k in keys if k in ticked and k not in mine]
    rest = [k for k in keys if k not in mine and k not in chosen]
    in_team = {
        k: clean(by_key[k].team, 60) if k in by_key else "" for k in rest if k.startswith("agent:")
    }
    parts = [("", mine), ("Ticked", chosen), ("Teams", [k for k in rest if k.startswith("team:")])]
    parts += [
        (t, [k for k, of in in_team.items() if of == t])
        for t in sorted(set(in_team.values()) - {""}, key=str.lower)
    ]
    parts.append(("Other agents", [k for k, of in in_team.items() if not of]))
    able = {k: by_key[k].able if k in by_key else True for k in keys}
    return [
        {"title": title, "rows": [(k, words_of[k], able[k]) for k in rows]}
        for title, rows in parts
        if rows
    ]


def menu(
    key: str,
    name: str,
    own: Sequence[Owner] | None,
    base: Sequence[Owner],
    choices: Sequence[domains.Choice],
    url: str,
    fields: dict[str, str],
    *,
    up: str = "",
    empty: str = "Not decided",
    short: bool = False,
    target: str = "#bn-root",
) -> dict[str, Any]:
    """One owner menu (`_owner_menu.html`). `own` = what is chosen on this row, None = nothing (the same as `up`, whose owners
    are `base`). Every press posts `fields` with `op` (add|remove|lead|same|own, see domains.apply_op) and `owner` to `url`,
    which answers the page body again. `key` is unique on the page and makes the ids."""
    shown = list(base if own is None else own)
    words = names(shown, choices)
    if not words:
        label = empty
    elif short:
        label = f"{words[0]} +{len(words) - 1}" if len(words) > 1 else words[0]
    else:
        label = ", ".join(words) if len(words) <= 3 else f"{', '.join(words[:2])} +{len(words) - 2}"
        if own is None and up:
            label += f" · same as {up}"
    ticked = [key_of(o) for o in own or ()]
    offered = {key_of(c) for c in choices}
    extra = [o for o in own or () if key_of(o) not in offered]  # gone, but he can still untick it
    groups = sections(choices, ticked, extra)
    if own is None and up:
        hint = "Tick someone to choose different owners here."
    elif own is None or not own:
        hint = (
            "Nobody ticked: you’re asked."
            if empty == "Ask me"
            else "Tick an agent, a team or yourself."
        )
    elif len(own) > 1:
        hint = "The lead splits the work and gives you one answer."
    else:
        hint = "Tick more to share it."
    return {
        "key": key, "name": name, "label": label, "full": ", ".join(words) or empty, "none": not shown and empty != "Ask me",
        "groups": groups, "ticked": ticked, "lead": ticked[0] if len(ticked) > 1 else "", "several": len(ticked) > 1,
        "up": up, "same": own is None and bool(up), "base": ", ".join(names(base, choices)) or empty,
        "hint": hint, "url": url, "fields": fields, "target": target,
    }  # fmt: skip


async def page(board: Board, now: datetime, opened: str = "") -> dict[str, Any]:
    """`opened`: the domain whose parts he was working in."""
    async with board.db.write() as c:  # one picture of everything; nothing is written
        rows = await domains.tree(c)
        own = await domains.own_lists(c)
        choices = await domains.choices(c, now, outside=True)
        cats = await domains.categories(c)
        clash = await domains.clash(c)
    url = "/dashboard/board/owners/pick"
    out: list[dict[str, Any]] = []
    for d in (x for x in rows if x.parent_id is None):
        parts = []
        for p in (x for x in rows if x.parent_id == d.id):
            parts.append(
                {"id": p.id, "name": clean(p.name, 60), "what": clean(p.description, 200), "raw": p,
                 "menu": menu(f"d-{p.id}", clean(p.name, 60), own.get(p.id), own.get(d.id, ()), choices, url,
                              {"domain": p.id}, up=clean(d.name, 60))}
            )  # fmt: skip
        who = []
        for p in (x for x in rows if x.parent_id == d.id):
            for word in names(p.owners, choices) or ["not decided"]:
                if word not in who:
                    who.append(word)
        out.append(
            {"id": d.id, "name": clean(d.name, 60), "what": clean(d.description, 200), "raw": d, "parts": parts,
             "who": ", ".join(who),
             "menu": menu(f"d-{d.id}", clean(d.name, 60), own.get(d.id), (), choices, url, {"domain": d.id})}
        )  # fmt: skip
    if not opened:
        opened = next((d["id"] for d in out if d["parts"]), "")
    rest = menu("d-rest", "things that fit no domain", own[domains.REST] or None, (), choices, url,
                {"domain": domains.REST}, empty="Ask me")  # fmt: skip
    speaking = set(await trust.speakers(board.db))
    speakers = await board.db.fetchall(  # the ones hub/trust takes as a speaker
        "SELECT id FROM agents WHERE revoked_at IS NULL AND trust_tier != 'external' AND kind NOT IN ('human','system')"
        " AND lifecycle='permanent' ORDER BY id"
    )
    return {
        "domains": out,
        "opened": opened,
        "rest": rest,
        "clash": clash,
        "clash_words": CLASH_WORDS,
        "speakers": [{"id": r["id"], "on": r["id"] in speaking} for r in speakers],
        "categories": [
            {"id": x.id, "name": clean(x.name, 60), "what": clean(x.what, 200), "effect": x.effect,
             "builtin": x.builtin, "values": [{"raw": v, "text": clean(v, 254)} for v in x.values]}
            for x in cats
        ],
        "effects": EFFECT_WORDS,
    }  # fmt: skip

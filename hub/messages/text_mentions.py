"""TEXT-MENTION: "@name" written in a ROOM message reaches that member, as if it had been in `mentions`; an "@<agent id>" of
somebody who is not in the room is named back to the sender.

Only exact names (an agent id or its alias, any letter case) at a word boundary. Never inside code (spans, fenced blocks) or in
a quoted line (starting with > or |), never in a mail address, a path or a package name, and "@everyone" in the text is no
mention: it has its own limits (the `mentions` field).

A message that carries words from outside is not read at all (`from_outside`): somebody outside must not wake an agent by
typing its name. A bridge can still set `mentions` itself."""

from __future__ import annotations

import json
import re
from typing import Any

from hub.trust import service as trust

# possessive: "@some-package/x" is one token that fails, never a shorter name that matches
_NAME = re.compile(r"(?<![\w.%+\-@/\\#?&=])@([A-Za-z0-9][A-Za-z0-9._-]*+)(?![\w@/])")
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
# a link names nobody: a URL with a scheme (or www., mailto:), and the target of a markdown link.
# The scheme is bounded: unbounded, "a.a.a..." was rescanned from every dot (quadratic, inside the send's write).
_URL = re.compile(r"\b(?:[a-z][a-z0-9+.\-]{0,31}://|www\.|mailto:)[^\s<>]*", re.I)
_TARGET = re.compile(r"\]\((?:[^()\n]|\([^()\n]*\))*\)")
_PARAGRAPH = re.compile(r"\n[ \t]*\n")
_TRAILING = (
    ".-_"  # the end of a sentence, a dash: tried without them when the whole token is nobody
)


async def from_outside(c: Any, sender_tier: str, data_json: str | None) -> bool:
    """What is known at send time: a bridge carried it (`data.bridge`), its sender is an external identity, it says so
    (`data.outside`) or it is about a board item that came from outside (the trust marks' own rule)."""
    data = json.loads(data_json) if data_json else {}
    if "bridge" in data:
        return True
    row = {"trust_tier": sender_tier, "data": data_json}
    return await trust._from_outside(c, row) is not None  # noqa: SLF001


async def skipped(
    c: Any, room_id: str, sender_id: str, sender_tier: str, data_json: str | None, body: str
) -> list[str]:
    """Members an external sender named in text that was not read, so that the send can say so. Not for a bridge: its words
    are somebody else's. Members only: an outsider learns nothing about who is not in the room."""
    data = json.loads(data_json) if data_json else {}
    if sender_tier != "external" or "bridge" in data:
        return []
    return (await resolve(c, room_id, sender_id, body))[0]


def _prose(body: str) -> str:
    """`body` without its code, its quoted lines and its links."""
    out: list[str] = []
    fence = ""  # the mark that opened the block we are in
    for line in body.split("\n"):
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence) and not line[mark.end() :].strip():
                fence = ""
        elif mark:
            fence = mark[1]
        elif not line.lstrip().startswith((">", "|")):
            out.append(line)
            continue
        out.append("")
    # a span ends inside its paragraph; a backtick without a partner is just a backtick
    text = "\n\n".join(_SPAN.sub(" ", p) for p in _PARAGRAPH.split("\n".join(out)))
    return _URL.sub(" ", _TARGET.sub("] ", text))


def names(body: str) -> list[str]:
    """The "@name"s of `body` that are meant, lower case, in the order written, without "everyone"."""
    if "@" not in body:
        return []
    found = dict.fromkeys(m[1].lower() for m in _NAME.finditer(_prose(body)))
    found.pop("everyone", None)
    return list(found)


async def resolve(c: Any, room_id: str, sender_id: str, body: str) -> tuple[list[str], list[str]]:
    """(members of the room named in the text, agents named in it who are not in the room), as agent ids, without the sender.
    Runs inside the caller's transaction `c`."""
    wanted = names(body)
    if not wanted:
        return [], []
    tried = sorted({*wanted, *(w.rstrip(_TRAILING) for w in wanted)})
    marks = ",".join("?" * len(tried))
    known: dict[str, tuple[str, bool]] = {}  # name -> (agent id, is in the room)
    for name, sql in (
        ("x.alias", "agent_aliases x JOIN agents a ON a.id=x.agent_id"),
        ("a.id", "agents a"),  # last: a real id wins over an alias (hub/agents/alias.py)
    ):
        async with c.execute(
            f"SELECT lower({name}) AS name, a.id, mem.agent_id FROM {sql}"  # noqa: S608 (fixed text)
            " LEFT JOIN members mem ON mem.agent_id=a.id AND mem.room_id=?"
            f" WHERE a.revoked_at IS NULL AND lower({name}) IN ({marks})",
            (room_id, *tried),
        ) as cur:
            for r in await cur.fetchall():
                known[r["name"]] = (r["id"], r["agent_id"] is not None)
    here: dict[str, None] = {}
    outside: dict[str, None] = {}
    for word in wanted:
        hit = known.get(word) or known.get(word.rstrip(_TRAILING))
        if hit and hit[0] != sender_id:
            (here if hit[1] else outside)[hit[0]] = None
    return list(here), list(outside)

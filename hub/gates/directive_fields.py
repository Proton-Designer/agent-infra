"""EVIDENCE-GATES P3: work that is sent says when it is done, what it may touch and what to return.

The fields are lines of the text itself (`done_when: …`), so no tool gains a parameter and every way of sending (MCP, REST, the
console form) is read the same. What happens on a missing one is the `directive_fields` gate's mode: observe sends it with a
warning, enforce refuses it. The owner is never checked."""

from __future__ import annotations

import re
from typing import Any

from hub.db.conn import Database
from hub.gates import service as gates
from hub.rooms.errors import HubError

REQUIRED = ("done_when", "may_touch", "return_format")
OPTIONAL = ("ruled_out", "refs", "allowed_outcome")  # allowed_outcome always includes blocked
HOW = "add lines `done_when: <command or checkable condition>`, `may_touch: <paths>`, `return_format: <what to send back>`"


# NIGHT-17: the fields are read as people write them: any case; a space, `_` or `-` between the words; "-", "#" or "**" in front; a
# heading with the text below it; two on one line; "Return:" and "Report:" for return_format. The same reader is in hub_teams/assets/hub_card.py
# (that one runs on team machines without the hub); tests/gates/test_fields_as_written.py holds both to the same cases.
_LINE = re.compile(
    r"^[ \t]*(?P<mark>(?:[-*>]|#{1,6})[ \t]*)?(?P<bold>\*\*|__)?(?P<name>done[ _-]?when|may[ _-]?touch|return(?:[ _-]?format)?|report)"
    r"(?:\*\*|__)?[ \t]*(?P<colon>:)?(?:\*\*|__)?(?P<rest>.*)$",
    re.I,
)
_NAMED = re.compile(
    r"^[ \t]*(?:[-*>][ \t]*)?(?:done_when|may_touch|return_format)\b", re.I
)  # it ends the block above
_INLINE = re.compile(r"(?<=[.;]) +(?=(?:done[ _]when|may[ _]touch|return[ _]format)[ \t]*:)", re.I)


def _label(line: str) -> tuple[str, str] | None:
    """(the word, what follows it on the line) when the line names a field: with a colon, or as a heading of its own."""
    m = _LINE.match(line)
    if not m:
        return None
    rest = m["rest"].strip()
    if not m["colon"]:
        heading = "#" in (m["mark"] or "") or m["bold"]
        if not heading or (rest and not rest.startswith("(")):
            return None
        rest = ""
    return m["name"].lower(), rest


def fields_in(text: str) -> dict[str, str]:
    """The fields the text holds, each with what it says (on its line, else on the lines below up to the next heading)."""
    lines = _INLINE.sub("\n", text).splitlines()
    got: dict[tuple[str, bool], str] = {}
    for i, line in enumerate(lines):
        if not (found := _label(line)):
            continue
        word, value = found
        if not value:
            below: list[str] = []
            for nxt in lines[i + 1 :]:
                if (
                    nxt.lstrip().startswith("#")
                    or _label(nxt)
                    or _NAMED.match(nxt)
                    or (below and not nxt.strip())
                ):
                    break
                if nxt.strip():
                    below.append(nxt.strip())
            value = " ".join(below)
        name = {"d": "done_when", "m": "may_touch", "r": "return_format"}[word[0]]
        if value := " ".join(value.split())[:500]:
            got.setdefault(
                (name, word == "report"), value
            )  # "Report:" only where nothing says "Return"
    names = ("done_when", "may_touch", "return_format")
    return {n: v for n in names if (v := got.get((n, False)) or got.get((n, True)))}


def missing(text: str) -> list[str]:
    found = fields_in(text)
    return [f for f in REQUIRED if f not in found]


async def check(db: Database, notifier: Any, agent_id: str, text: str) -> str:
    """ "" or the warning to hand back with what was sent. Raises (422) where the gate refuses."""
    lacking = missing(text)
    if not lacking:
        return ""
    verdict = await gates.check(
        db, notifier, "directive_fields", agent_id, f"missing {', '.join(lacking)}"
    )
    if verdict.blocked:
        raise HubError(422, f"{verdict.message}. To send it, {HOW}.")
    return f"{verdict.message}. Next time {HOW}." if verdict.message else ""


def compose(done_when: str, may_touch: str, return_format: str) -> str:
    """The console form's three boxes as lines."""
    given = zip(REQUIRED, (done_when, may_touch, return_format), strict=True)
    return "\n".join(f"{k}: {' '.join(v.split())}" for k, v in given if v.strip())

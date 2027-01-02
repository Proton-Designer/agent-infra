"""NEEDS-ANSWER: which of the things that wait for Ayman need an ANSWER. One rule, for the morning message now and for the new Home's
cards: open asks, cards that wait on him, and messages that require an ack or ask or request something; unsure, it counts. A fault a
machine reports is not a question, and what is left unread is only something to read."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from hub.console import home
from hub.db.conn import Database

FAULT_KINDS = (
    "disk_low",
)  # what a machine reports as broken (messages.data.kind, or any data.alert)
_URL = re.compile(r"https?://\S+")
_NOTHING = re.compile(
    r"\b(?:nothing (?:is |else is )?(?:needed|to do|for you)(?: from you)?|no (?:action|reply|answer) (?:is )?(?:needed|required)|"
    r"no need to (?:reply|answer|do anything))\b",
    re.I,
)
# an open offer asks nothing: "If something bothers you, tell me.", "Anything that looks wrong: just say it.". One that names
# a thing to approve, confirm, choose, decide or sign in to, or that ends in a question mark, still asks
_DO = r"(?:approve|confirm|choose|decide|sign in|please)"
_OFFER = re.compile(
    r"(?:^|(?<=[.!?:\n]))[ \t*_>-]*(?:if (?:something|anything|it|that|there|you(?:'d| would)? (?:want|like|have|see|spot))\b|anything\b)"
    rf"(?:(?!\b{_DO}\b)[^.?!\n])*?\b(?:tell me|say so|just say|write (?:it )?to me|let me know)\b"
    rf"(?:(?!\b{_DO}\b)[^.?!\n])*(?=[.!]|$)",
    re.I | re.M,
)
# "please" asks, also as the last word ("Restart it, please."); not in the one shape seen to ask nothing, "... only, please."
# with nothing after it. "waiting" does not ask in the shapes that real messages used about a thing and not about him.
_ASKS = re.compile(
    r"\?|\b(?:(?<!only )(?<!only, )please\b|please\b(?![\s)\]\"'*_`]*(?:[.!;…]|$))|"
    r"can you|could you|would you|will you|do you|should (?:i|we)|shall (?:i|we)|let me know|tell me|"
    r"your (?:ok|okay|yes|approval|call|decision|answer|go[- ]ahead)|needs? (?:you|your)|from you|until you|blocked|stuck|"
    r"(?<!cards )waiting(?!\s+(?:for (?:its|their) (?:final )?tests\b|to run\b))|"
    r"(?:i|we) (?:cannot|can't)|needed|approve|confirm|decide|choose|pick one|reply|answer|sign in|say)\b",
    re.I,
)


# an agent's own word that it needs nothing: "From you: nothing.", or only the open question (asked elsewhere). Only these
# fixed sentences are read as no ask, and only in the message they stand in: they never settle what another message asked,
# and anything else on the line ("nothing yet, but can you ...") stays and asks. A question that goes missing is the fault
_END = r"(?=[*_]*[ \t]*(?:\.|$))"
_LATER = r"(?: (?:right now|for now|now|yet|tonight|today))?"
_NONE_NOW = re.compile(
    rf"\bfrom you\b[^:\n]{{0,40}}:[*_ ]*nothing{_LATER}{_END}"
    rf"|\bnothing (?:is |else is )?needed from you{_LATER}{_END}"
    r"|\bfrom you\b[^:\n]{0,40}:[*_ ]*only the (?:one )?open question\b"
    r"(?:(?!\b(?:but|except|also|please|and|plus|sign|approve|send|confirm|decide|choose|pick|restart|tell|reply)\b)[^.?!;\n])*"
    r"(?=\.|$)(?:\.[*_ ]*(?:with )?no answer\b[^.?!\n]*)?",
    re.I | re.M,
)


def asks_now(text: str) -> bool:
    """asks(), without the sentence in which an agent says it needs nothing."""
    rest = _NONE_NOW.sub("", text)
    if rest != text and not rest.strip(" \t\n.*_-"):
        return False
    return asks(rest)


def asks(text: str) -> bool:
    """A question or a request of him. An empty text is unsure, so it counts."""
    said = _OFFER.sub("", _NOTHING.sub("", _URL.sub(" url ", text or "")))  # "please <a link>" asks
    return not (text or "").strip() or bool(_ASKS.search(said))


# where a sentence ends for certain: before a capital, so "e.g. the", "no. 5" and "2. the" stay whole; a flattened list's
# mark parts sentences only after a stop or a colon, so "the hub - or wait" stays whole
_SENTENCE = re.compile(r"(?<=[.?!])\s+(?=[A-Z\"'(])|(?<=[.?!:])\s+[-*•]\s+")
LONG = 140  # a message longer than this is not itself the question
_POINTS_BACK = re.compile(
    r"(?:is (?:that|this)|ok|okay)\b", re.I
)  # says nothing without the one before


def question_of(text: str) -> str:
    """The words a message is asked in, for Home and the widget alike: a long one (a report with a question somewhere in it)
    gives its question, if it has one."""
    return asking_sentence(text) if len(text) > LONG else text


def asking_sentence(text: str) -> str:
    """The first sentence of a long text that has a question mark. The whole text when none has one (a report with a "please"
    in it is still told from its start) or when the pick reads like the middle of a sentence."""
    parts = [p.strip() for p in _SENTENCE.split(text or "") if p.strip()]
    i = next((i for i, p in enumerate(parts) if "?" in _URL.sub("", p)), None)
    if i is None:
        return text
    chosen = parts[i]
    if chosen[0].islower() or chosen[0].isdigit():
        return text
    if i and (len(chosen) < 20 or _POINTS_BACK.match(chosen)):
        chosen = f"{parts[i - 1]} {chosen}"
    return chosen


@dataclass
class Split:
    answer: list[dict[str, Any]] = field(
        default_factory=list
    )  # Needs-you rows, as the card has them
    to_read: int = 0  # unread messages that ask nothing
    faults: list[str] = field(default_factory=list)  # what an unread message reports as broken


def _data(text: str | None) -> dict[str, Any]:
    try:
        d = json.loads(text) if text else None
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


async def split(db: Database, owner: str, rows: list[dict[str, Any]]) -> Split:
    """`rows` = needs_card.build(...)["rows"]. A row of one agent's unread messages stays only if one of them asks something; its
    title is then the newest that does."""
    out = Split()
    for row in rows:
        if (
            row.get("type") != "agent"
        ):  # a card, an open question, a project: each waits for a yes or a word
            out.answer.append(row)
            continue
        said = await db.fetchall(
            "SELECT m.body, m.kind, m.data, m.requires_ack FROM members mb JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
            " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq"
            " WHERE mb.agent_id=? AND m.sender_id=? ORDER BY m.seq",
            (owner, row["key"].removeprefix("agent:")),
        )
        asked = ""
        for m in said:
            data = _data(m["data"])
            if data.get("kind") in FAULT_KINDS or data.get("alert"):
                out.faults.append(m["body"] or "")
            elif (
                m["requires_ack"]
                or m["kind"] == "task"
                or home._asks(m["data"])
                or asks_now(m["body"] or "")
            ):
                asked = m["body"] or row["title"]
            else:
                out.to_read += 1
        if asked:
            out.answer.append(row | {"title": home._text(asked, 500)})
        elif not said or "permission prompt" in str(
            row.get("message")
        ):  # something else put it there
            out.answer.append(row)
    return out

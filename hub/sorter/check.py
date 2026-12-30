"""The raw answer of a session is not believed: ids only from the lists it was given, lengths capped, nothing hidden, no links,
no long stretch of the message itself. Anything off makes that conversation `unclear`, which goes to Ayman; never a skip, never
an exception."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from typing import Any

from hub.items.plan import clean
from hub.sorter import prompt
from hub.sorter.ports import VERDICTS, Batch, Conversation, Sorted

RUN_WORDS = 8  # more words in a row than this out of a message are not kept
RUN_CHARS = 60  # the same for text without spaces between words
NEUTRAL_SUMMARY = "A message, not summed up"
NEUTRAL_WHY = "No reason given in other words"
NOT_SORTED = "A message the sorter could not sort"
UNREAD = "A message that could not be read"
GUESSES_MAX = 3
READ = 4 * prompt.MESSAGE_MAX
_FIELDS = frozenset(prompt.SCHEMA["properties"]["answers"]["items"]["required"])
_TLD = (
    r"(?:com|net|org|io|ai|co|edu|gov|app|dev|info|biz|me|ly|xyz|top|zip|ru|cn|uk|de|example|test)"
)
_LINK = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]{1,20}://\S*|\b(?:mailto|tel|sms|data|javascript):\S+|\bwww\.\S+|"
    r"\S+@\S+\.\S+|\b(?:[\w-]+\.)+[\w-]{2,}/\S*|\b(?:[\w-]+\.)+" + _TLD + r"\b\S*)",
    re.I,
)
_WORD = re.compile(r"\w+")
# One-time codes. In any place: 6 to 8 digits in a row, and capitals and digits mixed up (A7F3K9). Near a word for a code or for
# signing in also: 4 or 5 digits, digits in groups (48 19 20), any letters and digits, digits as words. Amounts with their
# currency, times, dates and longer numbers are none.
_CODE_WORD = re.compile(
    r"\b(?:(?:pass|pin|zip)?codes?|otps?|pins?|tans?|2fa|mfa|two[- ]factor|pass(?:word|phrase|key)s?|passw\w*|verif\w*|"
    r"authenticat\w*|authori[sz]\w*|one[- ]time|log(?:s|ged|ging)?(?: \w+)?[ -]?(?:in|on)|logins?|"
    r"sign(?:s|ed|ing)?(?: \w+)?[ -]?(?:in|on|up)|signins?|unlock\w*|activat\w*|confirm\w*|security|token|"
    r"c[oó]digos?|kennw\w*|anmeld\w*|connexion)\b",
    re.I,
)
_AFTER = r"(?![\w%€$£¥]|[.,/:-]\d| ?(?:usd|eur|dollars?|euros?|bucks)\b)"
_BEFORE = r"(?<![\w$€£¥+])(?<!\d[.,/:-])(?<!(?:usd|eur) )"
_ANYWHERE = re.compile(
    rf"{_BEFORE}(?:[A-Z]{{1,3}}-)?\d{{6,8}}{_AFTER}"
    r"|(?<![\w-])(?=[A-Z\d]*[A-Z]\d+[A-Z])(?=(?:[A-Z]*\d){2})[A-Z\d]{5,12}(?![\w-])"
)
_NEAR = re.compile(
    rf"{_BEFORE}(?:[A-Za-z]{{1,3}}-)?\d{{4,8}}{_AFTER}"
    rf"|{_BEFORE}\d{{1,4}}(?:[ -]\d{{1,4}}){{1,7}}{_AFTER}"
    r"|(?<![\w-])(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z\d]{4,12}(?![\w-])"
    r"|\b(?:(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)[ ,-]+){3,}"
    r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine)\b",
    re.I,
)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE_BEFORE = re.compile(rf"\b(?:{_MONTH}(?: \d{{1,2}}(?:st|nd|rd|th)?,?)?|\d{{1,2}}\.) $", re.I)
_DATE = re.compile(
    r"(?:19|20)\d\d-(?:0?[1-9]|1[0-2])-(?:0?[1-9]|[12]\d|3[01])"  # 2027-01-14
    r"|(?:0?[1-9]|[12]\d|3[01])[ -](?:0?[1-9]|1[0-2])[ -](?:19|20)\d\d"
    r"|(?:0?[1-9]|1[0-2])[ -](?:0?[1-9]|[12]\d|3[01])[ -](?:19|20)\d\d"
    r"|\d{1,2}(?:st|nd|rd|th|am|pm|h)",
    re.I,
)
LEFT_OUT = "(number left out)"
CODE_NEAR = 40  # characters


def _words(text: str) -> list[str]:
    return _WORD.findall(unicodedata.normalize("NFKC", text).casefold())


class Seen:
    """The words of the batch, to tell a copy from a summary."""

    def __init__(self, conversations: Sequence[Conversation]) -> None:
        self.runs: set[tuple[str, ...]] = set()
        texts = []
        for conv in conversations:
            for m in conv.messages:
                for raw in (m.title, m.text):
                    if len(raw) > 2 * READ:  # the session saw no more than its two ends
                        raw = f"{raw[:READ]} {raw[-READ:]}"
                    words = _words(clean(raw, len(raw) + 1))
                    n = RUN_WORDS + 1
                    self.runs.update(tuple(words[i : i + n]) for i in range(len(words) - n + 1))
                    texts.append(" ".join(words))
        self.text = "\n".join(texts)

    def copies(self, line: str) -> bool:
        words = _words(line)
        n = RUN_WORDS + 1
        if any(tuple(words[i : i + n]) in self.runs for i in range(len(words) - n + 1)):
            return True
        joined = " ".join(words)
        return any(
            joined[i : i + RUN_CHARS] in self.text for i in range(len(joined) - RUN_CHARS + 1)
        )


def without_codes(text: str) -> str:
    """Takes out what looks like a one-time code. In doubt it goes: the message itself still has it."""

    def one(m: re.Match[str]) -> str:
        said, before = m[0], text[: m.start()]
        if _DATE.fullmatch(said):
            return said
        after_month = _DATE_BEFORE.search(before)
        if after_month and re.fullmatch(r"(?:\d{1,2} )?(?:19|20)\d\d", said):
            return said
        if said[0].isdigit() and " " in said or "-" in said:
            if not 4 <= sum(ch.isdigit() for ch in said) <= 8:
                return said
        words = [w.span() for w in _CODE_WORD.finditer(text)]
        near = any(a < m.end() + CODE_NEAR and b > m.start() - CODE_NEAR for a, b in words)
        return LEFT_OUT if near else said

    text = _ANYWHERE.sub(LEFT_OUT, text)
    return _NEAR.sub(one, text)


def line(value: str, limit: int, seen: Seen, instead: str) -> str:
    out = clean(value[: 4 * limit], 4 * limit)
    out = " ".join(_LINK.sub(" ", out).split())
    if seen.copies(out):
        return instead
    return clean(without_codes(out), limit)


def sender(conv: Conversation) -> str:
    """Who wrote last, besides Ayman."""
    others = [m for m in conv.messages if not m.outgoing] or list(conv.messages)
    return clean(others[-1].sender[:1000], prompt.SENDER_MAX) if others else ""


def _sorted(
    conv: Conversation,
    *,
    verdict: Any = "unclear",
    domain_id: str | None = None,
    project_id: str | None = None,
    new_name: str | None = None,
    summary: str = NOT_SORTED,
    why: str = "",
    sure: bool = False,
    categories: tuple[str, ...] = (),
    guesses: tuple[str, ...] = (),
) -> Sorted:
    return Sorted(
        verdict=verdict,
        domain_id=domain_id,
        project_id=project_id,
        new_name=new_name,
        summary=summary,
        why=why,
        sure=sure,
        categories=categories,
        aliases=tuple((m.source_id, m.outside_id) for m in conv.messages),
        sources=tuple(sorted({m.source_id for m in conv.messages})),
        guesses=guesses,
        at=max(m.at for m in conv.messages),
    )


def unsorted(conv: Conversation) -> Sorted:
    return _sorted(conv, summary=UNREAD if _unread(conv) else NOT_SORTED)


def _unread(conv: Conversation) -> bool:
    return all(m.unreadable for m in conv.messages)


def _shaped(a: dict[str, Any]) -> bool:
    return (
        set(a) == _FIELDS
        and a["verdict"] in VERDICTS
        and all(a[k] is None or isinstance(a[k], str) for k in ("domain_id", "project_id", "new_project"))
        and isinstance(a["summary"], str)
        and isinstance(a["why"], str)
        and isinstance(a["sure"], bool)
        and all(isinstance(a[k], list) and all(isinstance(x, str) for x in a[k]) for k in ("categories", "guesses"))
    )  # fmt: skip


def _one(a: dict[str, Any], conv: Conversation, batch: Batch, seen: Seen) -> Sorted:
    if not _shaped(a):
        return unsorted(conv)
    domains = {d.id for d in batch.domains}
    projects = {p.id: p for p in batch.projects}
    known = {k.id for k in batch.categories}
    verdict = a["verdict"]
    # "" is how a model may write null
    domain, project, name = (a[k] or None for k in ("domain_id", "project_id", "new_project"))
    wrong = (domain is not None and domain not in domains) or (
        project is not None and project not in projects
    )
    categories = tuple(dict.fromkeys(x for x in a["categories"] if x in known))
    guesses = [x for x in a["guesses"] if x in domains]
    domain = domain if domain in domains else None
    project = project if project in projects else None
    if project is not None:
        of = projects[project].domain_id
        if of is not None and domain is not None and of != domain:
            guesses += [domain, of]
            wrong = True
        else:
            domain = domain or (of if of in domains else None)
        name = None
    if name is not None:
        name = line(name, prompt.NAME_MAX, seen, "") or None
    summary = line(a["summary"], prompt.SUMMARY_MAX, seen, NEUTRAL_SUMMARY) or NEUTRAL_SUMMARY
    why = line(a["why"], prompt.WHY_MAX, seen, NEUTRAL_WHY)
    if summary == NEUTRAL_SUMMARY and why and why != NEUTRAL_WHY:
        summary = why  # says more of it than "not summed up", and passed the same check
    # a task needs a place: a domain, and a project or a name for one
    homeless = verdict in ("task", "context") and (
        (project is None and name is None) or (project is None and domain is None)
    )
    # never a skip in doubt, nor of what one of his categories applies to
    doubtful = verdict == "skip" and (not a["sure"] or bool(categories))
    # what could not be read may be the part that matters
    if any(m.unreadable for m in conv.messages):
        wrong = True
        if _unread(conv):
            name, summary, why = None, UNREAD, ""
    if wrong or homeless or doubtful:
        verdict = "unclear"
    if verdict == "unclear":
        guesses = ([domain] if domain else []) + guesses
    if verdict == "skip":
        project = name = None
    return _sorted(
        conv,
        verdict=verdict,
        domain_id=domain,
        project_id=project,
        new_name=name,
        summary=summary,
        why=why,
        sure=a["sure"] and verdict != "unclear",
        categories=categories,
        guesses=tuple(dict.fromkeys(guesses))[:GUESSES_MAX],
    )


def check(raw: Any, batch: Batch) -> dict[str, Sorted]:
    """One Sorted for every conversation of the batch, by its key."""
    answers: dict[str, list[dict[str, Any]]] = {c.key: [] for c in batch.conversations}
    for a in raw if isinstance(raw, list) else []:
        key = a.get("key") if isinstance(a, dict) else None
        if isinstance(key, str) and key in answers:
            answers[key].append(a)
    seen = Seen(batch.conversations)
    out = {}
    for conv in batch.conversations:
        got = answers[conv.key]
        out[conv.key] = _one(got[0], conv, batch, seen) if len(got) == 1 else unsorted(conv)
    return out

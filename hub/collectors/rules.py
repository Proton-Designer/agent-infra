"""Which mail becomes an item. Pure: header fields in, a verdict out. No model, and nothing a mail says makes it critical.

  own        the hub's own mail                                         nothing, and nothing about it is kept
  security   passwords, codes, sign-ins                                 the same, whoever sent it
  mail       a sender on the critical list, a person he named           an item
  travel     airline, hotel, train                                      an item
  recording  a call's recording or transcript                           an item (of that call, when the board has it)
  forwarded  something he forwarded to himself                          an item
  person     any other mail a person wrote                              one line with a count in the digest
  bulk       newsletters, automatic mail                                nothing

A sender counts as somebody only when Gmail itself checked the domain (DKIM or DMARC); the name shown beside the address never
counts. The two lists and the words are his, in hub_state, as JSON lists: whole addresses or whole domains."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.utils import getaddresses
from typing import Literal

from hub.bridges.gmail import GmailMessage
from hub.bridges.mailtext import gmail_received_on_top, scrub
from hub.collectors import travel
from hub.db.conn import Database

log = logging.getLogger("hub.collectors")

What = Literal["own", "security", "mail", "travel", "recording", "forwarded", "person", "bulk"]
ITEM = frozenset({"mail", "travel", "recording", "forwarded"})
CRITICAL_KEY, NAMED_KEY, WORDS_KEY = (
    "collect_critical_senders",
    "collect_named_people",
    "collect_critical_words",
)


@dataclass(frozen=True)
class Lists:
    critical: frozenset[str] = frozenset()
    named: frozenset[str] = frozenset()
    words: tuple[str, ...] = ()


@dataclass(frozen=True)
class Verdict:
    what: What
    critical: bool = False
    known: bool = False  # the sender is on one of the two lists


async def load_lists(db: Database) -> Lists:
    """Read at every pass: a change counts at once."""
    got: dict[str, list[str]] = {}
    for key in (CRITICAL_KEY, NAMED_KEY, WORDS_KEY):
        row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
        try:
            value = json.loads(row["value"]) if row and row["value"] else []
        except ValueError:
            value = None
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            log.warning("%s is not a JSON list of texts: taken as empty", key)
            value = []
        got[key] = [v.strip().lower() for v in value if v.strip()]
    return Lists(
        frozenset(v.removeprefix("@") for v in got[CRITICAL_KEY]),
        frozenset(v.removeprefix("@") for v in got[NAMED_KEY]),
        tuple(got[WORDS_KEY]),
    )


def on_list(address: str, entries: Collection[str]) -> bool:
    """The exact address, or its exact domain (a.example.com is not example.com)."""
    address = address.strip().lower()
    return address in entries or address.rpartition("@")[2] in entries


# ---- who sent it -----------------------------------------------------------------------------
_QUOTED, _COMMENT = re.compile(r'"[^"]*"'), re.compile(r"\([^()]*\)")


def sender_of(m: GmailMessage) -> str | None:
    """The address in From. None unless there is exactly one."""
    froms = m.header("From")
    if len(froms) != 1:
        return None
    found = [a for _, a in getaddresses([froms[0]])]
    return found[0].lower() if len(found) == 1 and "@" in found[0] else None


def checked(m: GmailMessage) -> bool:
    """Did Gmail find DKIM or DMARC good for the domain in From? Only Gmail's own header is read: the sender can write others
    below it, and can put any text into the quoted and bracketed parts of this one."""
    address = sender_of(m)
    ours = [
        v for v in m.header("Authentication-Results") if re.match(r"(?i)\s*mx\.google\.com\s*;", v)
    ]
    if address is None or len(ours) != 1 or not gmail_received_on_top(m):
        return False
    plain = _COMMENT.sub(" ", _QUOTED.sub(" ", ours[0]))
    if any(ch in plain for ch in '"()\\'):  # an escaped quote would have paired wrongly
        return False
    domain = address.rpartition("@")[2]
    for part in plain.lower().split(";")[1:]:
        words = part.split()
        for name in words[1:]:
            key, _, value = name.partition("=")
            value = value.rpartition("@")[2]
            if words[0] == "dmarc=pass" and key == "header.from" and value == domain:
                return True
            if (
                words[0] == "dkim=pass"
                and key in ("header.i", "header.d")
                and "." in value
                and (
                    value == domain or domain.endswith(f".{value}") or value.endswith(f".{domain}")
                )
            ):
                return True
    return False


# ---- what it is ------------------------------------------------------------------------------
_SECURITY = re.compile(
    r"\b(?:pass(?:word|code|key|phrase)s?|otp|(?:verification|security|login|log-?in|access|confirmation|authenti\w+|one[- ]time|"
    r"single[- ]use|sign[- ]?in) (?:code|pin|link|key)s?|your (?:\w+ ){0,3}(?:code|pin)|code(?= is\b|\s*:)|\d{4,8} is your|"
    r"two[- ](?:factor|step)|2[- ]?(?:fa|sv|step|factor)|sign(?:ed)?[- ]?in|log(?:ged)?[- ]?in|new (?:device|login)|"
    r"verif(?:y|ication)|security (?:alert|notice|notification|update)|(?:account|suspicious|unusual) (?:recovery|activity|access)|"
    r"reset your|confirm your (?:e-?mail|account|identity))\b",
    re.I,
)
_TRAVEL = re.compile(
    r"\b(?:gate (?:has )?chang\w*|new gate|boarding pass(?:es)?|e-?tickets?|itinerary|check-?in (?:is )?(?:now )?open|time to check in|"
    r"(?:trip|flight|travel|hotel|room|stay|train|rail|airline) (?:\w+ )?(?:confirm\w*|chang\w*|updat\w*|delay\w*|cancel\w*|"
    r"status|receipt|itinerary|reservation|booking|reminder)|"
    r"(?:chang\w*|updat\w*|confirm\w*|delay\w*|cancel\w*)(?: \w+){0,2} your (?:\w+ )?(?:trip|flight|stay|train|hotel)|"
    r"your (?:upcoming )?(?:trip|flight|stay|train) (?:to|on|at|from|is|has))\b",
    re.I,
)
_FLIGHT_WORD = re.compile(r"\b(?:flight|gate|depart\w*|board\w*|delay\w*|cancel\w*)\b", re.I)
_OFFER = re.compile(
    r"%|\b(?:off|sale|deals?|save|offers?|win|points|miles|rewards?|from \$)\b", re.I
)
_RECORDING = re.compile(
    r"\b(?:recording|transcript|meeting (?:notes|summary|recap|records?))\b", re.I
)
_ANSWER = re.compile(r"^\s*(?:re|fwd?|aw|wg)\s*:", re.I)
_FORWARD = re.compile(r"^\s*fwd?\s*:", re.I)
_ROBOT = re.compile(
    r"^(?:(?:no|do|donot|not)[-_.]?(?:not[-_.]?)?reply|mailer-daemon|postmaster|bounces?|notifications?|alerts?|news(?:letter)?|marketing)\b",
    re.I,
)
_QUIET_TABS = frozenset(
    {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS", "CATEGORY_UPDATES"}
)
# a private mailbox is no airline, whatever its subject says
_MAILBOXES = frozenset(
    "gmail.com googlemail.com outlook.com hotmail.com live.com yahoo.com icloud.com me.com aol.com proton.me".split()
)


def subject_of(m: GmailMessage) -> str:
    raw = (m.header("Subject") or [""])[0]
    if "=?" in raw:
        try:
            raw = str(make_header(decode_header(raw)))
        except (HeaderParseError, LookupError, ValueError):
            pass
    return " ".join(scrub(raw).split())


def labels(m: GmailMessage) -> frozenset[str]:
    return frozenset(m.extra.get("labels", ()))


def ignored(found: Collection[str]) -> bool:
    """Sent, draft, spam, trash. SENT and INBOX together is a mail he sent to himself."""
    return (
        "DRAFT" in found
        or "SPAM" in found
        or "TRASH" in found
        or ("SENT" in found and "INBOX" not in found)
    )


def _is_security(m: GmailMessage, subject: str) -> bool:
    return bool(
        _SECURITY.search(subject)
        or m.header("X-Account-Notification-Type")  # Google's own account mails
        or any(v.strip().endswith(":account-notifier") for v in m.header("Feedback-ID"))
    )


def _is_bulk(m: GmailMessage, address: str | None) -> bool:
    automatic = [v.strip().lower() for v in m.header("Auto-Submitted")]
    return bool(
        address is None
        or m.header("List-Unsubscribe")
        or m.header("List-Id")
        or any(v.strip().lower() in ("bulk", "list", "junk") for v in m.header("Precedence"))
        or any(v != "no" for v in automatic)
        or labels(m) & _QUIET_TABS
        or _ROBOT.match(address)
    )


def _is_travel(m: GmailMessage, address: str, subject: str) -> bool:
    """By its subject. An airline's change mail is automatic mail, so the marks of a newsletter do not stop it; an offer does."""
    if address.rpartition("@")[2] in _MAILBOXES or _ANSWER.match(subject):
        return False
    if "CATEGORY_PROMOTIONS" in labels(m) or _OFFER.search(subject):
        return False
    return bool(
        _TRAVEL.search(subject) or (_FLIGHT_WORD.search(subject) and travel.flight_number(subject))
    )


def judge(m: GmailMessage, lists: Lists, hub_mail: str = "") -> Verdict:
    """`hub_mail`: the address the hub sends from. The caller has dropped what `ignored` says."""
    subject, address = subject_of(m), sender_of(m)
    if subject.upper().startswith("[HUB]") or (hub_mail and address == hub_mail.strip().lower()):
        return Verdict("own")
    if _is_security(m, subject):
        return Verdict("security")
    if "SENT" in labels(m):  # Gmail's own mark: nobody else can write it
        to = getaddresses([*m.header("To"), *m.header("Cc")])
        return Verdict("forwarded" if _FORWARD.match(subject) and len(to) == 1 else "bulk")
    if address and checked(m):
        critical = on_list(address, lists.critical)
        known = critical or on_list(address, lists.named)
        if _is_travel(m, address, subject):
            return Verdict("travel", critical, known)
        if _RECORDING.search(subject) and not _ANSWER.match(subject):
            return Verdict("recording", critical, known)
        if known:
            return Verdict("mail", critical, known)
    return Verdict("bulk" if _is_bulk(m, address) else "person")

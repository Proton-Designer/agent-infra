"""Item 30 (~/dev/agent-hub-night/designs/30-company-brain.md): which notes of this brain may be OFFERED to the company brain.

Other people's agents read the company brain, so nothing is offered unless all of these hold, and the answer to any doubt is no:
  - it is under Business;
  - Ayman marked that note: the tag `company`;
  - nothing in its title, summary or tags reads as private or restricted (brain/visibility's words), and it is not archived
    or superseded;
  - and Ayman was shown it by title and said "offer" (`brain company-review`, `brain company-decide`). A list of words will
    always miss one, so nothing goes on the words' say-so: they only put the doubtful ones (money, health, law, dismissal,
    family, contact details, "do not share", a draft) at the top of what he is asked. A yes holds for the title, summary and
    tags he saw: when they change, he is asked again.
A marked note that is kept back is named by its id with the reason, never by its title.
What is offered is a pointer (Drive id, title, type, when it changed). No summary, no body, no path, no links.

This decides only. It sends nothing and grants nothing: the company side reads Drive with its own rights. Off unless
BRAIN_COMPANY_LINK is on."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from brain.visibility import sensitive

MARK = "company"
TOP = "business"
OFF = "the company link is off (BRAIN_COMPANY_LINK)"
PRIVATE = "kept back: private or restricted"
ARCHIVED = "kept back: archived or replaced"
NOT_ASKED = "kept back: you have not been asked"
SAID_NO = "kept back: you said so"
OFFER, KEEP = "offer", "keep"
# Words that make a note one to look at twice. They decide nothing: they sort what he is asked.
_MATTER = re.compile(
    r"\b(?:"
    # money
    r"bank\w*|iban|swift code|account (?:no|number|details)|(?:credit|debit) card|sort code|payroll|payslips?|salar\w*|wages?"
    r"|bonus\w*|compensation|loans?|debts?|overdue|invoices?|payments?|owes?|owed|refunds?"
    # health
    r"|sick\w*|ill|illness\w*|health\w*|medic\w*|doctor|hospital\w*|diagnos\w*|therap\w*|surgery|pregnan\w*|maternity|paternity"
    r"|parental leave|disabilit\w*|injur\w*"
    # law
    r"|lawsuits?|legal\w*|lawyers?|attorneys?|court|litigation|sue[ds]?|suing|dispute\w*|claims?|settlement|complaint\w*|police"
    r"|subpoena|nda|breach\w*"
    # dismissal and conduct
    r"|dismiss\w*|fired|firing|terminat\w*|lay(?:ing)?[ -]?offs?|laid off|redundan\w*|resign\w*|disciplin\w*|grievance\w*"
    r"|harass\w*|performance (?:review|plan|issue)s?"
    # family
    r"|famil\w*|wife|husband|spouse|son|daughter|child\w*|kids?|parents?|mother|father|brother|sister|wedding|divorc\w*|funeral"
    # contact details and the author's own word
    r"|phone\w*|mobile number|whatsapp|home address|do not (?:share|forward|distribute|circulate)|don'?t (?:share|forward)"
    r"|not (?:to be shared|for (?:sharing|distribution|circulation))|drafts?"
    r")\b",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"\+?\d[\d ().-]{7,}\d")  # a phone or account number written out
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.\w+")


def _private_matter(text: str) -> bool:
    # dates first (they are not numbers to keep back), then a tag's joiners are spaces: "do-not-share"
    text = " ".join(_DATE.sub(" ", text).replace("_", " ").replace("-", " ").split())
    numbers = any(sum(c.isdigit() for c in m) >= 9 for m in _NUMBER.findall(text))
    return bool(sensitive(text) or _MATTER.search(text) or _EMAIL.search(text) or numbers)


def _marked(note: Mapping[str, Any]) -> bool:
    domain = str(note.get("domain") or "")
    if domain != TOP and not domain.startswith(TOP + "/"):
        return False
    return bool(note.get("drive_id")) and MARK in [
        str(t).casefold() for t in note.get("tags") or []
    ]


def _said(note: Mapping[str, Any]) -> str:
    """Title, summary and the other tags, as one text."""
    tags = sorted(str(t).casefold() for t in note.get("tags") or [])
    return ". ".join(
        [str(note.get("title") or ""), str(note.get("summary") or ""), *(t for t in tags if t != MARK)]
    )  # fmt: skip


def stamp(note: Mapping[str, Any]) -> str:
    return hashlib.sha256(_said(note).encode()).hexdigest()[:16]


def _never(note: Mapping[str, Any]) -> str:
    """Why it is not even asked about; "" when it may be."""
    if sensitive(_said(note).replace("_", " ").replace("-", " ")):
        return PRIVATE
    tags = [str(t).casefold() for t in note.get("tags") or []]
    folders = str(note.get("path") or "").casefold().split("/")[:-1]
    if str(note.get("status") or "").casefold() in ("archived", "superseded") or any(
        "archive" in x for x in [*folders, *tags]
    ):
        return ARCHIVED
    return ""


def why_kept(note: Mapping[str, Any], answers: Mapping[str, Any]) -> str:
    """Why a marked Business note is not offered; "" when it is."""
    if why := _never(note):
        return why
    got = answers.get(str(note.get("drive_id")))
    if not isinstance(got, Mapping) or got.get("stamp") != stamp(note):
        return NOT_ASKED
    return "" if got.get("answer") == OFFER else SAID_NO


def to_ask(
    notes: Iterable[Mapping[str, Any]], answers: Mapping[str, Any]
) -> list[tuple[Mapping[str, Any], bool]]:
    """(note, doubtful) still to be shown to him, the doubtful ones first."""
    waiting = [
        (n, _private_matter(_said(n))) for n in notes if _marked(n) and why_kept(n, answers) == NOT_ASKED
    ]  # fmt: skip
    return sorted(waiting, key=lambda x: (not x[1], str(x[0]["drive_id"])))


def kept_back(
    notes: Iterable[Mapping[str, Any]], answers: Mapping[str, Any]
) -> list[tuple[str, str]]:
    """(drive_id, why) of every marked Business note that is not offered."""
    return sorted(
        (str(n["drive_id"]), why) for n in notes if _marked(n) and (why := why_kept(n, answers))
    )


def load_answers(path: str) -> dict[str, Any]:
    """His answers so far. A file that cannot be read offers nothing."""
    try:
        got = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def decide(path: str, note: Mapping[str, Any], answer: str) -> None:
    if answer not in (OFFER, KEEP):
        raise ValueError(f"answer: {OFFER} or {KEEP}")
    if not _marked(note):
        raise ValueError("not a Business note marked for the company")
    if why := _never(note):
        raise ValueError(why)
    target = Path(path).expanduser()
    answers = load_answers(path) | {str(note["drive_id"]): {"answer": answer, "stamp": stamp(note)}}
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(answers, indent=1) + "\n")
    os.replace(tmp, target)


def page(notes: Iterable[Mapping[str, Any]], answers: Mapping[str, Any]) -> dict[str, Any]:
    """What the Brain page shows him: the titles still to answer, doubtful first, and how the rest stand."""
    notes = list(notes)
    return {
        "waiting": [
            {"id": str(n["drive_id"]), "title": str(n.get("title") or ""), "doubtful": doubtful}
            for n, doubtful in to_ask(notes, answers)
        ],
        "offered": len(pointers(notes, answers)),
        "kept": sum(why != NOT_ASKED for _id, why in kept_back(notes, answers)),
    }


def pointers(
    notes: Iterable[Mapping[str, Any]], answers: Mapping[str, Any]
) -> list[dict[str, str]]:
    return sorted(
        (
            {
                "drive_id": str(n["drive_id"]), "title": str(n.get("title") or ""), "type": str(n.get("type") or ""),
                "modified_time": str(n.get("modified_time") or ""),
            }
            for n in notes
            if _marked(n) and not why_kept(n, answers)
        ),
        key=lambda p: p["drive_id"],
    )  # fmt: skip

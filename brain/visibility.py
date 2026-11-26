"""THE decision "is this note shown to a reader, and in which domain" (W2-6 review). The indexer (what gets into the graph, and so
what brain/mcp/scope.py can ever return), read_note's live re-check, the proposal applier and the write guard's audience check all
call `decide`; none of them keeps rules of its own. A table test runs the same cases through every caller.

Fail closed (TASK-231, W2-12): the private folder, anything that says or may be trying to say "private", and a domain that cannot
be read where the folder allows a restricted one, all hide the note."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from brain import v2 as frontmatter
from brain.docs import doc_is_private
from brain.mcp.access import ALIASES, RESTRICTED
from brain.parser import (
    ParsedNote,
    domain_for,
    is_private_head,
    may_hold_restricted,
    parse_note,
    slugify,
    title_from_filename,
)

PRIVATE_FOLDER = "_private"  # a TOP-LEVEL folder with this name (any case) is never shown
BROKEN_PREFIX = (
    "broken frontmatter: "  # the finding's reason (W2-12): fixed words and an error class
)
_MAY_HIDE = re.compile(r"visib|private", re.IGNORECASE)
# Words that say something may be restricted (the Deen domain), private, or for Ayman alone. For text that is NOT a note with a
# header to ask (a task, a ledger line): whatever is about to leave the place it was written is checked against these.
_SENSITIVE = re.compile(
    "|".join(
        [
            *(r.rsplit("/", 1)[-1] for r in RESTRICTED),
            r"qur.?an", r"hadith", r"sala[ht]", r"namaz", r"pray(?:er|ing)", r"tahajjud", r"fajr", r"zakat", r"ramadan",
            r"fiqh", r"islam", r"sadaqa", r"umrah", r"\bhajj\b", r"\bdua\b",
            r"private", r"confidential", r"personal", r"secret", r"password", r"credential", r"owner[-_ ]?only",
            r"ayman.?s? (?:eyes )?only", r"only (?:for )?ayman", r"eyes only", r"salary", r"payslip", r"medical",
            r"health records?", r"tax(?:es)? return", r"bank statement", r"passport", r"visa application",
        ]
    ),
    re.IGNORECASE,
)  # fmt: skip
# Arabic-script letters: the hub cannot tell what they say, so they count
_ARABIC = re.compile("[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufefc]")


@dataclass(frozen=True)
class Verdict:
    note: (
        ParsedNote | None
    )  # what a reader may know of it (stripped to a pointer when its header does not parse)
    private: bool = False  # it says so, or lies in the private folder
    why: str = ""  # hidden because it cannot be told (fixed words, no note text)

    @property
    def shown(self) -> bool:
        return self.note is not None and not self.private and not self.why


def may_be_hidden(text: str) -> bool:
    """For a header that does not parse: could it be trying to say the note is private? The whole block (or, never closed, the
    whole text) is searched for the words, however they were written. A false positive only leaves a note out."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    return bool(_MAY_HIDE.search(frontmatter.block(text) or text))


def sensitive(text: str) -> bool:
    """True when `text` may be about something restricted or private. A false positive only keeps something back."""
    return bool(_SENSITIVE.search(text) or _ARABIC.search(text))


def restricted(domain: str) -> bool:
    """Is `domain` a restricted one (or under it), under its old top-level name too?"""
    top, _, rest = domain.casefold().partition("/")
    domain = ALIASES.get(top, top) + ("/" + rest if rest else "")
    return any(domain == r or domain.startswith(r + "/") for r in RESTRICTED)


def _stripped(name: str, path: str, note: ParsedNote) -> ParsedNote:
    """A note whose header does not parse is a bare pointer: title from the file name, domain from the folders, and nothing
    read out of its text."""
    title = title_from_filename(name)
    error = (note.parse_error or "frontmatter: ValueError").split(":")[1].strip()
    return ParsedNote(
        title=title,
        slug=slugify(title),
        domain=domain_for(path),
        metadata_only=note.metadata_only,
        parse_error=note.parse_error,
        broken=True,
        schema=[BROKEN_PREFIX + error],
    )


def decide(
    text: str | None,
    *,
    name: str,
    folders: Sequence[str],  # folder names from the Brain root down to the note's folder
    doc: bool = False,  # a Google Doc: `text` is its normalised export
    strict: bool = False,  # indexer v2
    size: int | None = None,
    head: str | None = None,  # an oversize file: only its first bytes (text is then None)
) -> Verdict:
    path = "/".join([*folders, name])
    if folders and folders[0].casefold() == PRIVATE_FOLDER:
        return Verdict(None, private=True)
    if doc:
        if text is not None and doc_is_private(text):  # near the top, in any shape
            return Verdict(None, private=True)
        if text is None and may_hold_restricted(path):  # too large to export
            return Verdict(None, why="export is too large")
    head_matter: str | None = None
    seen = head if head is not None else text
    if not doc and seen is not None and is_private_head(seen):  # also oversize notes and bad YAML
        return Verdict(None, private=True)
    if head is not None:
        if frontmatter.unclosed(head):
            return Verdict(None, why="frontmatter is longer than what is read")
        head_matter = frontmatter.block(head)
    note = parse_note(text, filename=name, path=path, size=size, strict=strict)
    if head_matter is not None:  # metadata only, but the declared domain still counts
        top = parse_note(head_matter, filename=name, path=path, strict=strict)
        note.domain, note.domain_unsure = top.domain, top.domain_unsure
        note.parse_error, note.broken, note.private = top.parse_error, top.broken, top.private
    if note.private:
        return Verdict(None, private=True)
    if note.broken:  # v2: never guess what it says
        error = _stripped(name, path, note).schema[0]
        # it may be trying to say "private", or the folder allows it to name a restricted domain
        if may_be_hidden(head_matter or text or "private"):
            return Verdict(None, why=f"{error}; may be private")
        if may_hold_restricted(path) or restricted(domain_for(path)):
            return Verdict(None, why=f"{error}; domain cannot be determined or is restricted")
        return Verdict(_stripped(name, path, note))
    if note.domain_unsure and may_hold_restricted(path):
        return Verdict(None, why="domain cannot be determined")
    return Verdict(note)


def both_ways(
    text: str, *, name: str, folders: Sequence[str], doc: bool = False
) -> tuple[Verdict, Verdict]:
    """(v1 reading, v2 reading) of a whole note, for a caller that does not know which indexer built the graph: it shows the
    note only if BOTH would."""
    one, two = (
        decide(text, name=name, folders=folders, doc=doc, strict=s, size=0) for s in (False, True)
    )  # size=0: read the header however big
    return one, two

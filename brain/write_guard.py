"""TASK-245 (Brain v2 §5.5): the one check every Brain write passes when BRAIN_WRITE_GUARDS=1. Deterministic, no model, no I/O.

It only ever REFUSES. A refusal is (reason, message): the reason is a fixed word that is counted, the message says what class of
thing was wrong and never repeats the text that matched. A secret or hidden character already in the note does not block an
unrelated edit: only what the write ADDS is refused."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from contextvars import ContextVar
from difflib import SequenceMatcher

import yaml

from brain import v2
from brain.docs import doc_is_private, normalize_export
from brain.parser import RESTRICTED, domain_for, may_hold_restricted, parse_note
from hub.invisible import BIDI, is_invisible

REWRITE_FRACTION = 0.60  # of the old body's words that a write may drop or replace
REWRITE_FLOOR_WORDS = (
    80  # a shorter body is exempt: changing one sentence of three is not a rewrite
)
_MAX_DIFF_WORDS = 20_000  # above this the comparison is by line (word diffing is quadratic)

Refusal = tuple[str, str]

_SECRETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("a private key block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    ("an AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("a Google API key or token", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}|\bya29\.[0-9A-Za-z_\-]{20,}")),
    ("an Anthropic API key", re.compile(r"\bsk-ant-[0-9A-Za-z_\-]{20,}")),
    ("an OpenAI API key", re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-)?[0-9A-Za-z_\-]{32,}")),
    ("a GitHub token", re.compile(r"\bgh[pousr]_[0-9A-Za-z]{30,}|\bgithub_pat_[0-9A-Za-z_]{40,}")),
    ("a Slack token", re.compile(r"\bxox[abprs]-[0-9A-Za-z\-]{10,}")),
    ("a hub token", re.compile(r"\bahk_[0-9A-Za-z_\-]{20,}")),
    ("a bearer token", re.compile(r"(?i)\bbearer[ \t]+(?=[0-9A-Za-z._~+/=\-]*[0-9])[0-9A-Za-z._~+/=\-]{20,}")),
    (
        "a password",
        re.compile(
            r"""(?i)(["'])(?:password|passwd|pwd)\1[ \t]*:[ \t]*(["'])(?!\*{3}|\.{3}|<|\$|\{)(?:(?!\2)[^\n]){4,}\2"""
        ),
    ),
    # `password: value` where the value is the one word that ends the line (prose about passwords is not a password)
    (
        "a password",
        re.compile(
            r"(?im)\b(?:password|passwd|pwd)\**[ \t]*[:=][ \t]*\**[\"'`]?"
            r"(?!\*{3}|\.{3}|<|\$|\{)[^\s\"'`<>|*]{4,}[\"'`]?\**[ \t]*(?:\||$)"
        ),
    ),
)  # fmt: skip
# what the Brain's readers append when they cut a note (brain/mcp/budget.py, preview and paging)
_MARKERS = (
    re.compile(r"truncated, call with offset=\d+"),
    re.compile(r"more headings, call with section="),
)
_ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")
_SCALAR_KEYS = ("title", "type", "status", "summary", "domain", "owner", "created", "visibility")
_LIST_KEYS = ("tags", "aliases")


def enabled() -> bool:
    """BRAIN_WRITE_GUARDS=1, from the environment or `.env` like the other Brain settings. Off by default; on only ever
    adds refusals."""
    from brain.mcp.config import BrainMcpSettings

    return BrainMcpSettings().write_guards


def _norm(text: str, doc: bool) -> str:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return normalize_export(text) if doc else text


def _added(pattern: re.Pattern[str], old: str, new: str) -> bool:
    before = Counter(m.group(0) for m in pattern.finditer(old))
    return bool(Counter(m.group(0) for m in pattern.finditer(new)) - before)


# In a note's TEXT these are ordinary typing, not hiding: single direction marks (they cannot reorder a span, unlike the
# overrides and isolates) anywhere, and the joiners between two Arabic-script letters (Urdu and Persian spelling).
_MARKS = frozenset("\u200e\u200f\u061c")
_JOINERS = frozenset("\u200c\u200d")
# the secret patterns read the text without them: a character allowed in prose must not split a token in two
_UNSPLIT = {ord(c): None for c in _MARKS | _JOINERS}
_ARABIC = ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFC))


def _arabic(ch: str) -> bool:
    """An Arabic-script letter or the mark on one."""
    return any(a <= ord(ch) <= b for a, b in _ARABIC) and unicodedata.category(ch)[0] in "LM"


def _hidden(text: str, strict: bool) -> Counter[str]:
    """The invisible characters of `text` that a write may not add. `strict` (names): every one of them."""
    out: Counter[str] = Counter()
    for i, ch in enumerate(text):
        if not is_invisible(ch):
            continue
        if not strict and (
            ch in _MARKS
            or (
                ch in _JOINERS
                and 0 < i < len(text) - 1
                and _arabic(text[i - 1])
                and _arabic(text[i + 1])
            )
        ):
            continue
        out[ch] += 1
    return out


def scan(new: str, old: str = "", *, strict: bool = False) -> Refusal | None:
    """Secrets and invisible characters that `new` has and `old` did not. `strict`: a file or folder name, not note text."""
    # a Google Doc export escapes punctuation (`ahk\_…`): look at the text as it reads
    plain_old, plain_new = (_ESCAPED.sub(r"\1", t.removeprefix("\ufeff")) for t in (old, new))
    bare_old, bare_new = (t.translate(_UNSPLIT) for t in (plain_old, plain_new))
    for what, pattern in _SECRETS:
        if _added(pattern, bare_old, bare_new):
            return (
                "secret",
                f"this write would put {what} into a note: secrets never go into the Brain (keep them in Keychain "
                "or 1Password and write where they are kept, not what they are)",
            )
    # per character: swapping one hidden character for another is an addition too
    added = _hidden(plain_new, strict) - _hidden(plain_old, strict)
    if added:
        what = (
            "a text-direction (bidi) control"
            if set(added) & BIDI
            else "a zero-width or hidden character"
        )
        codes = ", ".join(sorted(f"U+{ord(c):04X}" for c in added)[:3])
        return (
            "invisible_chars",
            f"this write would add {what} ({codes}): remove it and send the text again",
        )
    return None


def _bad_frontmatter(old: str, new: str) -> Refusal | None:
    head = v2.block(new)
    if v2.block(old) and head == v2.block(old):
        return None  # the header is untouched: a body fix is not held back by what was already wrong with it
    if not head:
        if v2.block(old):
            return ("frontmatter", "this write would lose the note's frontmatter header")
        if v2.unclosed(new) and not v2.unclosed(old):
            return ("frontmatter", "the frontmatter opens with --- and never closes")
        return None
    inner = "\n".join(head.rstrip("\n").split("\n")[1:-1])
    try:
        meta = yaml.load(inner, Loader=v2.StrictLoader)  # noqa: S506 - a BaseLoader: builds only text, lists and maps
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at header line {mark.line + 1}" if mark else ""
        return (
            "frontmatter",
            f'the frontmatter would not parse{where}: quote any value that holds ": " or starts with a symbol',
        )
    if meta is None:
        return None
    if not isinstance(meta, dict):
        return ("frontmatter", "the frontmatter would no longer be `key: value` lines")
    for key in _SCALAR_KEYS:
        if key in meta and not isinstance(meta[key], str):
            return ("frontmatter", f"`{key}` would become a list or a mapping instead of text")
    for key in _LIST_KEYS:
        v = meta.get(key, "")
        if isinstance(v, dict) or (isinstance(v, list) and not all(isinstance(x, str) for x in v)):
            return ("frontmatter", f"`{key}` would no longer be text or a list of text")
    return None


def changed_fraction(old: str, new: str) -> float:
    """How much of the old BODY a write drops or replaces (0 = only additions). Frontmatter is not counted."""
    a, b = (t[len(v2.block(t)) :] for t in (old, new))
    x, y = a.split(), b.split()
    if len(x) < REWRITE_FLOOR_WORDS:
        return 0.0
    if max(len(x), len(y)) > _MAX_DIFF_WORDS:
        x, y = a.splitlines(), b.splitlines()
    kept = sum(m.size for m in SequenceMatcher(None, x, y, autojunk=False).get_matching_blocks())
    return 1 - kept / len(x)


def check(old: str | None, new: str, *, doc: bool = False) -> Refusal | None:
    """May `new` be written over `old`? `old` None = a new note. `doc` = the text of a Google Doc (header paragraphs)."""
    before = "" if old is None else _norm(old, doc)
    after = _norm(new, doc)
    if found := scan(after, before):
        return found
    if any(_added(m, before, after) for m in _MARKERS) or (
        old is not None and after.rstrip().endswith(" …") and not before.rstrip().endswith(" …")
    ):
        return (
            "truncated",
            "the new text carries a reader's truncation mark: it was built from a cut copy of the note",
        )
    if found := _bad_frontmatter(before, after):
        return found
    if old is not None and changed_fraction(before, after) > REWRITE_FRACTION:
        return (
            "rewrite",
            f"this would replace more than {REWRITE_FRACTION:.0%} of the note's body: use a proposal, "
            "or change it in smaller edit_note steps",
        )
    return None


def check_whole_replace(
    current: str, new: str, read_cap: int, *, doc: bool = False
) -> Refusal | None:
    """A caller sends a whole new body: it must have been able to read the whole old one."""
    before, after = _norm(current, doc), _norm(new, doc).rstrip()
    if len(current) > read_cap and len(after) < len(before.rstrip()):
        return (
            "truncated",
            f"the note is longer than the {read_cap} characters a read returns, and the new text is shorter: "
            "it was built from a cut copy. Use edit_note",
        )
    if len(after) < len(before.rstrip()) and len(after) >= 200 and before.startswith(after):
        return (
            "truncated",
            "the new text is the beginning of the note and stops early: it was built from a cut read. Use edit_note",
        )
    return None


def check_name(old_name: str, new_name: str) -> Refusal | None:
    if old_name.casefold().endswith(".md"):
        stem = new_name[:-3] if new_name.casefold().endswith(".md") else ""
        if not stem.strip(" ."):
            return ("name", "a .md note keeps the .md ending and a name before it")
    return scan(new_name, old_name, strict=True)


# ---- who can see a note (TASK-246): no change to that without Ayman -------------------------------------------------------------
# None = a direct write; False = the proposal applier without his yes; True = a proposal he accepted after being told what changes.
ACCEPTED: ContextVar[bool | None] = ContextVar("brain_audience_accepted", default=None)
# a Doc's header paragraphs are not always read as a header (a heading may sit above them): any change to such a line counts
_HEADER_KEY = re.compile(r"^\W*(domain|visibility)\W*:(.*)$", re.IGNORECASE)
_DOC_HEAD_LINES = 40

Audience = tuple[
    bool, str, tuple[str, ...]
]  # hidden, domain, (a Doc's own domain/visibility lines)


def audience(text: str, name: str, folders: list[str], *, doc: bool = False) -> Audience:
    """Who the Brain would show this note to if it held `text` and lay under `folders` (root first), by the indexer's rules:
    the top-level private folder and `visibility: private` hide it; its domain decides who may read it; a `domain:` that cannot
    be read where the note could be restricted hides it too (TASK-231)."""
    text = _norm(text, doc)
    path = "/".join([*folders, name])
    note = parse_note(text, filename=name, path=path, size=0)  # size=0: read the header however big
    hidden = (
        note.private
        or bool(folders and folders[0].casefold() == "_private")
        or (doc and doc_is_private(text))
        or (note.domain_unsure and may_hold_restricted(path))
    )
    lines: list[str] = []
    if doc:
        for raw in [ln for ln in text.split("\n") if ln.strip()][:_DOC_HEAD_LINES]:
            if m := _HEADER_KEY.match(raw.strip()):
                lines.append(f"{m.group(1)}:{m.group(2)}".casefold().replace(" ", ""))
    return hidden, domain_for(path) if note.private else note.domain, tuple(lines)


def check_audience(before: Audience, after: Audience) -> Refusal | None:
    """Refused when who can see the note would differ. The message names the kind of change and the domains (folder names), never
    anything from the text."""
    if before == after:
        return None
    if before[0] != after[0]:
        what = "it would be hidden (private)" if after[0] else "it would stop being hidden"
    elif before[1] != after[1]:
        restricted = any(after[1] == r or after[1].startswith(r + "/") for r in RESTRICTED)
        what = f"its domain would change from {before[1]} to {after[1]}" + (
            " (restricted)" if restricted else ""
        )
    else:
        what = "its domain/visibility header lines would change"
    return (
        "audience",
        f"it changes who can see the note: {what}. Only Ayman allows that, by accepting a proposal",
    )

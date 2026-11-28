"""Google Docs as notes (Phase 5, TASK-028).

A Google Doc is indexed like an `.md` note: Drive exports it (text/markdown, falling back to
text/plain), the bytes are parsed IN MEMORY and dropped (ADR 0001: pointers only, nothing is stored
or cached). Docs have no md5, so change detection uses modifiedTime. The Docs exporter escapes
markdown punctuation (`\\[\\[Link\\]\\]`) and flattens a frontmatter block into plain paragraphs, so the
export is normalised here before the normal parser sees it."""

from __future__ import annotations

import re

from brain.drive import DriveError
from brain.parser import is_private_head

GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
EXPORT_MARKDOWN = "text/markdown"
EXPORT_PLAIN = "text/plain"
EXPORT_CAP = (
    1_000_000  # an export larger than this is not parsed (metadata only), same as .md notes
)
# Keys of the frontmatter-like header at the top of a Doc (docs/10 §3).
HEADER_KEYS = frozenset(
    {
        "type", "tags", "aliases", "summary", "status", "owner", "created", "domain",
        "visibility", "relations", "title", "superseded_by", "abstract", "topics", "abstract_by", "abstract_body",
    }
)  # fmt: skip
_ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")  # backslash + ASCII punctuation
_HEADER_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|(?:\*\s+){2,}\*|_{3,})\s*$")


_PRIVATE_LINE = re.compile(r"^visibility\s*[:=\-\u2013\u2014]?\s*private\b")
_SCAN_LINES = 40
_NOISE = re.compile(r"[\s*_`\\#>\"'|\[\](){}]+")  # emphasis, escapes, quotes, table pipes


def doc_is_private(text: str) -> bool:
    """Fail closed: True if a Doc says `visibility: private` anywhere near the top, in any shape the
    exporter or a person may produce (frontmatter, `key: value` paragraph after an unknown key or a
    `# Title`, **bold**, table cell). Scans the first 40 non-empty lines of the export, case-insensitive,
    markdown emphasis stripped. When in doubt, private: a false positive only hides a note."""
    if is_private_head(text):
        return True
    seen = 0
    for raw in text.lstrip("\ufeff").replace("\r\n", "\n").split("\n"):
        line = _NOISE.sub(" ", _ESCAPED.sub(r"\1", raw)).strip().casefold()
        if not line:
            continue
        seen += 1
        if seen > _SCAN_LINES:
            break
        if _PRIVATE_LINE.match(line):
            return True
    return False


def is_too_large(e: DriveError) -> bool:
    """Our own cap (413) or Google's export size limit (403 exportSizeLimitExceeded)."""
    return e.status == 413 or e.reason in ("exportSizeLimitExceeded", "exportTooLarge")


def normalize_export(text: str) -> str:
    """Make a Docs export look like an .md note: unescape punctuation, and turn a leading run of
    `key: value` paragraphs into a `---` frontmatter block. Any key is accepted in the run, provided
    at least one is a known header key; `# Title` lines before the run are kept after the block."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    text = _ESCAPED.sub(r"\1", text)
    if text.startswith("---"):
        return text  # a real frontmatter block survived the export
    lines = text.split("\n")
    header: list[str] = []
    titles: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        m = _HEADER_LINE.match(s)
        if m:
            header.append(f"{m.group(1).lower()}: {m.group(2)}")
        elif s.startswith("#") and not header:
            titles.append(lines[i])
        else:
            break
        i += 1
    if not any(h.split(":", 1)[0] in HEADER_KEYS for h in header):
        return text
    if i < len(lines) and _RULE.match(lines[i]):
        i += 1  # a horizontal rule closing the header
    return "---\n" + "\n".join(header) + "\n---\n" + "\n".join([*titles, *lines[i:]])

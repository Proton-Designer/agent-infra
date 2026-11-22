"""Google Docs as notes (Phase 5, TASK-028).

A Google Doc is indexed like an `.md` note: Drive exports it (text/markdown, falling back to
text/plain), the bytes are parsed IN MEMORY and dropped (ADR 0001: pointers only, nothing is stored
or cached). Docs have no md5, so change detection uses modifiedTime. The Docs exporter escapes
markdown punctuation (`\\[\\[Link\\]\\]`) and flattens a frontmatter block into plain paragraphs, so the
export is normalised here before the normal parser sees it."""

from __future__ import annotations

import re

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
        "visibility", "relations", "title", "superseded_by",
    }
)  # fmt: skip
_ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")  # backslash + ASCII punctuation
_HEADER_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|(?:\*\s+){2,}\*|_{3,})\s*$")


def normalize_export(text: str) -> str:
    """Make a Docs export look like an .md note: unescape punctuation, and turn a leading run of
    `key: value` paragraphs (known keys only) into a `---` frontmatter block."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    text = _ESCAPED.sub(r"\1", text)
    if text.startswith("---"):
        return text  # a real frontmatter block survived the export
    lines = text.split("\n")
    header: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        m = _HEADER_LINE.match(s)
        if m and m.group(1).lower() in HEADER_KEYS:
            header.append(f"{m.group(1).lower()}: {m.group(2)}")
            i += 1
            continue
        break
    if not header:
        return text
    if i < len(lines) and _RULE.match(lines[i]):
        i += 1  # a horizontal rule closing the header
    return "---\n" + "\n".join(header) + "\n---\n" + "\n".join(lines[i:])

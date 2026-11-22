"""Markdown note -> ParsedNote (docs/10 §3). Pure functions: no I/O, no Drive, no graph.

Contract with humans and agents: frontmatter optional, `[[Target]]` / `[[Target|label]]` /
`[[Target#Heading]]` link to `Target`, links in code are ignored, `relations:` keys map to a
fixed whitelist (anything else becomes a generic RELATES edge carrying the key as data), broken
YAML never blocks indexing, and files over 1 MB are indexed by metadata only.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from frontmatter.default_handlers import YAMLHandler

from brain.model import (
    DEFAULT_DOMAIN,
    DEFAULT_TYPE,
    RELATION_WHITELIST,
    GenericRelation,
    Link,
    ParsedNote,
)

__all__ = ["RELATION_WHITELIST", "GenericRelation", "Link", "ParsedNote", "parse_note"]

MAX_PARSE_BYTES = 1_000_000  # larger files: metadata only
DOMAIN_LEVELS = 2  # domain = first two folder levels (area/project); scopes are prefix-based
SUMMARY_AUTO_MAX = 280
SUMMARY_EXPLICIT_MAX = 300

_WHITELIST = frozenset(RELATION_WHITELIST)

_ATTACHMENT_EXT = re.compile(
    r"\.(png|jpe?g|gif|svg|webp|bmp|heic|pdf|mp3|m4a|wav|mp4|mov|webm|zip|csv|xlsx?|docx?|pptx?)$",
    re.IGNORECASE,
)
_WIKILINK = re.compile(r"\[\[([^\[\]\n]+?)\]\]")
_INLINE_CODE = re.compile(r"(`+)(.+?)\1", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_FRONTMATTER_BLOCK = re.compile(r"\A---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", re.DOTALL)


# --------------------------------------------------------------------------------------------
# names
# --------------------------------------------------------------------------------------------
def normalize_name(name: str) -> str:
    """Key for case-insensitive title/alias/stub matching."""
    return " ".join(name.split()).casefold()


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")


def title_from_filename(filename: str) -> str:
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return re.sub(r"\.md$", "", base, flags=re.IGNORECASE).strip() or base


# --------------------------------------------------------------------------------------------
# domain
# --------------------------------------------------------------------------------------------
def _segment(name: str) -> str:
    return re.sub(r"\s+", "-", name.strip().casefold())


def domain_for(path: str | None, declared: str | None = None) -> str:
    """Frontmatter `domain:` wins; else the note's first TWO folder levels under the brain root,
    lowercased (`Business/MyHomeBase/Clients/Acme/x.md` -> `business/myhomebase`); folders
    starting with `_` at the top level map to `system:<name>`; notes at the root are `inbox`.
    Scope checks are prefix-based on this value. No folder names are hardcoded."""
    if declared and declared.strip():
        return declared.strip().casefold()
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p]
    folders = parts[:-1]  # drop the file name
    if not folders:
        return DEFAULT_DOMAIN
    top = folders[0]
    if top.startswith("_"):
        return "system:" + (_segment(top.lstrip("_")) or "system")
    return "/".join(_segment(f) for f in folders[:DOMAIN_LEVELS])


# --------------------------------------------------------------------------------------------
# wikilinks and markdown structure
# --------------------------------------------------------------------------------------------
def _target_of(inner: str) -> str | None:
    """`T`, `T|label`, `T#Heading`, `T^block`, `T#H|label` -> `T` (None if nothing is left)."""
    target = inner.replace("\\|", "|").split("|", 1)[0]
    target = re.split(r"[#^]", target, maxsplit=1)[0]
    target = " ".join(target.split())
    if not target or _ATTACHMENT_EXT.search(target):
        return None
    return target


def _display_of(inner: str) -> str:
    inner = inner.replace("\\|", "|")
    if "|" in inner:
        return inner.split("|", 1)[1].strip() or (_target_of(inner) or "")
    return _target_of(inner) or inner.strip()


def _strip_fences(text: str) -> str:
    """Drop fenced code blocks (``` and ~~~, closed by a fence of the same char and >= length;
    an unclosed fence runs to the end of the document, as in CommonMark)."""
    out: list[str] = []
    fence: tuple[str, int] | None = None
    for line in text.split("\n"):
        if fence is None:
            m = _FENCE_OPEN.match(line)
            if m:
                fence = (m.group(1)[0], len(m.group(1)))
                continue
            out.append(line)
        else:
            m = re.match(rf"^ {{0,3}}({re.escape(fence[0])}{{{fence[1]},}})[ \t]*$", line)
            if m:
                fence = None
    return "\n".join(out)


def _prose(text: str) -> str:
    """Body with code (fenced and inline) and HTML comments removed: what counts for links."""
    text = _strip_fences(text)
    text = _HTML_COMMENT.sub(" ", text)
    return _INLINE_CODE.sub(" ", text)


def extract_links(body: str, own_names: frozenset[str] = frozenset()) -> list[Link]:
    """Wikilink targets in order of first appearance with counts. Self-links are dropped."""
    counts: dict[str, int] = {}
    spelling: dict[str, str] = {}
    for m in _WIKILINK.finditer(_prose(body)):
        target = _target_of(m.group(1))
        if target is None:
            continue
        key = normalize_name(target)
        if key in own_names:
            continue
        spelling.setdefault(key, target)
        counts[key] = counts.get(key, 0) + 1
    return [Link(spelling[k], n) for k, n in counts.items()]


def auto_summary(body: str) -> str:
    """First non-heading paragraph, wikilinks shown as their label, <= 280 chars."""
    para: list[str] = []
    for raw in _strip_fences(_HTML_COMMENT.sub(" ", body)).split("\n"):
        line = raw.strip()
        if not line:
            if para:
                break
            continue
        if line.startswith("#") or re.fullmatch(r"[-*_=]{3,}", line):
            if para:
                break
            continue
        para.append(line)
    text = " ".join(para)
    text = _WIKILINK.sub(lambda m: _display_of(m.group(1)), text)
    text = " ".join(text.split())
    if len(text) > SUMMARY_AUTO_MAX:
        text = text[: SUMMARY_AUTO_MAX - 1].rstrip() + "…"
    return text


# --------------------------------------------------------------------------------------------
# frontmatter values
# --------------------------------------------------------------------------------------------
def _strings(value: Any) -> list[str]:
    """Flatten scalars / lists / nested lists to non-empty strings (`[[X]]` unquoted in YAML is
    a nested list `[["X"]]`, so nesting is flattened and read as a wikilink target)."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for v in value:
            out.extend(_strings(v))
        return out
    if isinstance(value, (dt.date, dt.datetime)):
        return [value.isoformat()]
    if isinstance(value, dict):
        return []
    s = str(value).strip()
    return [s] if s else []


def _scalar(value: Any) -> str | None:
    items = _strings(value)
    return items[0] if items else None


def _targets(value: Any) -> list[str]:
    """Wikilink targets in a relation value: `"[[A]]"`, `[[A]]`, `["[[A|x]]", B]`, plain `A`."""
    out: list[str] = []
    for s in _strings(value):
        found = [t for m in _WIKILINK.finditer(s) if (t := _target_of(m.group(1)))]
        if found:
            out.extend(found)
        elif "[[" not in s:
            t = " ".join(s.split())
            if t:
                out.append(t)
    return out


def _dedupe(items: list[str], *, key=normalize_name) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for i in items:
        k = key(i)
        if k not in seen:
            seen.add(k)
            out.append(i)
    return out


def _list_field(value: Any) -> list[str]:
    items: list[str] = []
    for s in _strings(value):
        items.extend(p.strip() for p in s.split(",")) if isinstance(value, str) else items.append(s)
    return [i for i in items if i]


def _relation_type(key: str) -> str:
    return re.sub(r"[\s\-]+", "_", key.strip()).upper()


def _split_relations(meta: dict[str, Any], note: ParsedNote) -> None:
    def add(rel: str, targets: list[str]) -> None:
        if targets:
            note.relations.setdefault(rel, []).extend(targets)

    owner = _targets(meta.get("owner"))
    if owner:
        note.owner = owner[0]
        add("OWNER", owner)
    raw = meta.get("relations")
    if isinstance(raw, dict):
        for key, value in raw.items():
            targets = _targets(value)
            rel = _relation_type(str(key))
            if rel in _WHITELIST:
                add(rel, targets)
            else:
                kind = " ".join(str(key).split())[:64].casefold()
                note.generic_relations.extend(GenericRelation(kind, t) for t in targets)
    elif raw is not None:
        note.warnings.append("relations: expected a mapping; ignored")
    for rel, targets in list(note.relations.items()):
        note.relations[rel] = _dedupe(targets)
    seen: set[tuple[str, str]] = set()
    unique: list[GenericRelation] = []
    for g in note.generic_relations:
        k = (g.kind, normalize_name(g.target))
        if k not in seen:
            seen.add(k)
            unique.append(g)
    note.generic_relations = unique


# --------------------------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------------------------
def parse_note(
    text: str | None,
    *,
    filename: str,
    path: str | None = None,
    size: int | None = None,
) -> ParsedNote:
    """Parse one note.

    `filename` is the Drive file name (title fallback); `path` the path under the brain root
    including the file name (domain); `size` the byte size Drive reported. `text=None` or a size
    over 1 MB yields a metadata-only note (title, domain; no body-derived fields).
    """
    note = ParsedNote(title=title_from_filename(filename))
    note.slug = slugify(note.title)
    note.domain = domain_for(path)
    if text is None or (size if size is not None else len(text.encode("utf-8"))) > MAX_PARSE_BYTES:
        note.metadata_only = True
        note.warnings.append("metadata only (no text or larger than 1 MB)")
        return note

    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    body = text
    meta: dict[str, Any] = {}
    if text.startswith("---"):
        try:
            handler = YAMLHandler()
            block, body = handler.split(text)
            loaded = handler.load(block)
            if loaded is None:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("frontmatter is not a mapping")
            meta = loaded
            body = body.strip("\n")
        except Exception as e:  # broken YAML, non-mapping, odd types: never block indexing
            note.parse_error = f"frontmatter: {type(e).__name__}: {str(e).splitlines()[0][:200]}"
            body = _FRONTMATTER_BLOCK.sub("", text, count=1)

    declared_title = _scalar(meta.get("title"))
    if declared_title:
        note.title = declared_title
        note.slug = slugify(declared_title)
    note.type = (_scalar(meta.get("type")) or DEFAULT_TYPE).casefold()
    note.aliases = _dedupe(_list_field(meta.get("aliases")))
    note.tags = _dedupe([t.lstrip("#").strip().casefold() for t in _list_field(meta.get("tags"))])
    note.tags = [t for t in note.tags if t]
    note.status = _scalar(meta.get("status"))
    note.created = _scalar(meta.get("created"))
    note.domain = domain_for(path, _scalar(meta.get("domain")))
    _split_relations(meta, note)

    explicit = _scalar(meta.get("summary"))
    if explicit:
        note.summary = " ".join(explicit.split())[:SUMMARY_EXPLICIT_MAX]
        note.summary_source = "explicit"
    else:
        note.summary = auto_summary(body)
        note.summary_source = "auto" if note.summary else ""

    own = frozenset(normalize_name(n) for n in [note.title, *note.aliases])
    note.links = extract_links(body, own)
    return note

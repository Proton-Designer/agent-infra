"""Markdown note -> ParsedNote (docs/10 §3). Pure functions: no I/O, no Drive, no graph.

Contract with humans and agents: frontmatter optional, `[[Target]]` / `[[Target|label]]` /
`[[Target#Heading]]` link to `Target`, links in code are ignored, `relations:` keys map to a
fixed whitelist (anything else becomes a generic RELATES edge carrying the key as data), broken
YAML never blocks indexing, and files over 1 MB are indexed by metadata only.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from typing import Any

import yaml
from frontmatter.default_handlers import YAMLHandler

from brain import v2
from brain.mcp.access import ALIASES, RESTRICTED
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
MAX_FRONTMATTER_BYTES = 16 * 1024  # a larger frontmatter block is not parsed at all
MAX_STRINGS = 1000  # items flattened out of one frontmatter value
MAX_NESTING = 4
MAX_TITLE = 200
MAX_TYPE = 40
MAX_SHORT = 200  # status, created, alias, link target
MAX_TAGS = 50
MAX_TAG_LEN = 64
MAX_ALIASES = 50
MAX_RELATION_TARGETS = 100  # per relation type / in total for generic relations
MAX_LINKS = 500
MAX_SEGMENT = 64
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
_PRIVATE_FLAG = re.compile(
    r"^[ \t]*visibility[ \t]*:[ \t]*[\"']?private\b", re.IGNORECASE | re.MULTILINE
)
_FRONTMATTER_BLOCK = re.compile(r"\A---[ \t]*\n.*?\n---[ \t]*(?:\n|\Z)", re.DOTALL)


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that refuses anchors and aliases: shared objects make tiny documents expand
    exponentially (a few hundred bytes can mean 10^9 strings), and notes are written by agents."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        ev = self.peek_event()
        if isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None) is not None:
            raise yaml.constructor.ConstructorError(
                None, None, "anchors and aliases are not allowed in frontmatter", ev.start_mark
            )
        return super().compose_node(parent, index)


_TOP_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:(?:[ \t]+(.*))?$")


def _lenient_meta(block: str) -> dict[str, Any]:
    """Frontmatter that is not valid YAML as a whole (typically an unquoted `: ` inside a summary)
    must not lose its good keys: parse each top-level key on its own, with its indented
    continuation, and keep a value that still does not parse as plain text. Same safe loader."""
    chunks: list[list[str]] = []
    for line in block.split("\n"):
        if _TOP_KEY.match(line.rstrip()):
            chunks.append([line.rstrip()])
        elif (
            chunks and (line[:1] in (" ", "\t") or line.lstrip().startswith("- ")) and line.strip()
        ):
            chunks[-1].append(line.rstrip())
    out: dict[str, Any] = {}
    for chunk in chunks[:200]:
        m = _TOP_KEY.match(chunk[0])
        assert m
        key, text = m.group(1), "\n".join(chunk)
        try:
            loaded = yaml.load(text, Loader=_NoAliasLoader)
            out[key] = loaded[key] if isinstance(loaded, dict) and key in loaded else None
        except Exception:
            raw = (m.group(2) or "").strip()
            plain = len(chunk) == 1 and raw and raw[0] not in "[{:|>&*!%@`\"'"
            out[key] = (
                raw if plain else None
            )  # a half-written list or quote is dropped, not guessed
    return {k: v for k, v in out.items() if v is not None}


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


def is_private_head(text: str) -> bool:
    """True if the note's frontmatter says `visibility: private`. Textual on purpose: it must work
    on a truncated download and on frontmatter that does not parse (fail closed: a note whose YAML
    is broken but contains the flag is still private)."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")[: MAX_FRONTMATTER_BYTES + 1024]
    if not text.startswith("---"):
        return False
    m = _FRONTMATTER_BLOCK.match(text)
    block = m.group(0) if m else text  # no closing fence in the head: scan what we have
    return bool(_PRIVATE_FLAG.search(block))


# --------------------------------------------------------------------------------------------
# domain
# --------------------------------------------------------------------------------------------
SEGMENT_OK = re.compile(r"^[a-z0-9-]{1,64}$")  # the grantable domain segment (hub scopes: same)


def _segment(name: str) -> str:
    """Folder name -> domain segment: ascii-fold, lowercase, every run of other characters becomes
    '-', trimmed, <= 64 chars (`R&D` -> `r-d`, `Résumé` -> `resume`, `Q4_Plan` -> `q4-plan`).
    Whatever a folder is called, a `brain:read:<domain>` scope can name its domain. Renaming a
    folder changes its domain (and so who can read it)."""
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", folded.casefold()).strip("-")[:MAX_SEGMENT].strip("-")
    return slug or "folder"


def folder_domain(path: str | None) -> str:
    """The note's first TWO folder levels under the brain root, lowercased
    (`Business/MyHomeBase/Clients/Acme/x.md` -> `business/myhomebase`); folders starting with `_`
    at the top level map to `system:<name>`; notes at the root are `inbox`. No folder names are
    hardcoded."""
    parts = [p for p in (path or "").replace("\\", "/").split("/") if p]
    folders = parts[:-1]  # drop the file name
    if not folders:
        return DEFAULT_DOMAIN
    top = folders[0]
    if top.startswith("_"):
        return "system:" + (_segment(top.lstrip("_")) or "system")
    return "/".join(_segment(f) for f in folders[:DOMAIN_LEVELS])


def _normalize_declared(declared: str) -> str | None:
    """A declared domain, slugified per segment like folders; None if unusable (empty segment,
    more than two levels, or a ':' which only a `_` folder may produce)."""
    if ":" in declared:
        return None
    segments = declared.strip().strip("/").split("/")
    if not 1 <= len(segments) <= DOMAIN_LEVELS or any(not seg.strip() for seg in segments):
        return None
    slugs = [_segment(seg) for seg in segments]
    return "/".join(slugs) if all(SEGMENT_OK.match(x) for x in slugs) else None


def resolve_domain(path: str | None, declared: str | None = None) -> tuple[str, str | None]:
    """(domain, warning). A frontmatter `domain:` may only NARROW the folder-derived domain:
    after normalisation (`[a-z0-9-/]`, at most two levels, no ':') it is accepted only if it equals
    the folder domain or sits under it. Anything else (a forged `system:*`, `public`, another
    area) is ignored with a warning, so a note can never widen or move its own scope."""
    folder = folder_domain(path)
    if declared is None or not declared.strip():
        return folder, None
    d = _normalize_declared(declared)
    if d is None:
        return folder, f"domain: {declared.strip()[:60]!r} is not a valid domain; using {folder!r}"
    if d == folder or d.startswith(folder + "/"):
        return d, None
    return folder, f"domain: {d!r} is outside {folder!r}; using the folder domain"


def in_restricted(domain: str) -> bool:
    """Is `domain` a restricted one (or under it), under its old top-level name too?"""
    top, _, rest = domain.casefold().partition("/")
    domain = ALIASES.get(top, top) + ("/" + rest if rest else "")
    return any(domain == r or domain.startswith(r + "/") for r in RESTRICTED)


def may_hold_restricted(path: str | None) -> bool:
    """True if a note at `path` could have narrowed itself into a restricted domain (personal/deen)."""
    below = folder_domain(path) + "/"
    return any(r.startswith(below) for r in RESTRICTED)


def domain_for(path: str | None, declared: str | None = None) -> str:
    return resolve_domain(path, declared)[0]


# --------------------------------------------------------------------------------------------
# wikilinks and markdown structure
# --------------------------------------------------------------------------------------------
def _target_of(inner: str) -> str | None:
    """`T`, `T|label`, `T#Heading`, `T^block`, `T#H|label` -> `T` (None if nothing is left)."""
    target = inner.replace("\\|", "|").split("|", 1)[0]
    target = re.split(r"[#^]", target, maxsplit=1)[0]
    target = " ".join(target.split())
    if not target or len(target) > MAX_SHORT or _ATTACHMENT_EXT.search(target):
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


_LIST_ITEM = re.compile(r"^\s{0,3}([-*+]|\d{1,9}[.)])\s")


def _strip_indented_code(text: str) -> str:
    """Drop 4-space/tab indented code blocks: they start after a blank line (or the start of the
    document) and are not list continuations."""
    out: list[str] = []
    prev_blank, in_list = True, False
    for line in text.split("\n"):
        indented = line.startswith(("    ", "\t")) and line.strip() != ""
        if indented and prev_blank and not in_list:
            continue
        if line.strip():
            if not line.startswith((" ", "\t")) or _LIST_ITEM.match(line):
                in_list = bool(_LIST_ITEM.match(line))
        prev_blank = not line.strip()
        out.append(line)
    return "\n".join(out)


def _prose(text: str) -> str:
    """Body with code (fenced, indented and inline) and HTML comments removed: what counts for
    links. Inline code cannot span a blank line, so it is matched per paragraph."""
    text = _strip_fences(text)
    text = _HTML_COMMENT.sub(" ", text)
    text = _strip_indented_code(text)
    return "\n\n".join(_INLINE_CODE.sub(" ", para) for para in re.split(r"\n[ \t]*\n", text))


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
    a nested list `[["X"]]`, so nesting is flattened and read as a wikilink target).

    Bounded: at most MAX_STRINGS items, MAX_NESTING levels, each container visited once, so no
    frontmatter value can make this expand without limit."""
    out: list[str] = []
    seen: set[int] = set()

    def walk(v: Any, depth: int) -> None:
        if len(out) >= MAX_STRINGS or v is None:
            return
        if isinstance(v, (list, tuple, set)):
            if depth >= MAX_NESTING or id(v) in seen:
                return
            seen.add(id(v))
            for item in v:
                walk(item, depth + 1)
        elif isinstance(v, (dt.date, dt.datetime)):
            out.append(v.isoformat())
        elif not isinstance(v, dict):
            text = str(v).strip()
            if text:
                out.append(text)

    walk(value, 0)
    return out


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


def _capped(items: list[Any], limit: int, what: str, note: ParsedNote) -> list[Any]:
    if len(items) > limit:
        note.warnings.append(f"{what}: more than {limit} entries; extra ignored")
        return items[:limit]
    return items


def _relation_type(key: str) -> str:
    return re.sub(r"[\s\-]+", "_", key.strip()).upper()


def frontmatter_value(text: str, key: str) -> Any:
    """The value of one top-level header key as it is written (strings, lists, maps), or None. For a header that parses."""
    inner = v2.block(text).rstrip("\n").split("\n")[1:-1]
    try:
        meta = yaml.load("\n".join(inner), Loader=v2.StrictLoader)  # noqa: S506 - builds text, lists and maps only
    except yaml.YAMLError:
        return None
    return meta.get(key) if isinstance(meta, dict) else None


def _split_relations(meta: dict[str, Any], note: ParsedNote, top_related: bool = False) -> None:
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
    if (
        top_related
    ):  # W2-6: `related_to:` on its own line, where an accepted link suggestion is written
        add("RELATED_TO", _targets(meta.get("related_to")))
    for rel, targets in list(note.relations.items()):
        note.relations[rel] = _capped(
            _dedupe(targets), MAX_RELATION_TARGETS, f"relation {rel}", note
        )
    seen: set[tuple[str, str]] = set()
    unique: list[GenericRelation] = []
    for g in note.generic_relations:
        k = (g.kind, normalize_name(g.target))
        if k not in seen:
            seen.add(k)
            unique.append(g)
    note.generic_relations = _capped(unique, MAX_RELATION_TARGETS, "generic relations", note)


# --------------------------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------------------------
def parse_note(
    text: str | None,
    *,
    filename: str,
    path: str | None = None,
    size: int | None = None,
    strict: bool = False,
) -> ParsedNote:
    """Parse one note. `strict` is indexer v2 (TASK-218): scalars are not coerced, broken frontmatter is not guessed at,
    and the v2 fields are read and linted.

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
    if is_private_head(text):
        # Nothing else is computed: no title, summary, links or relations leave this function.
        return ParsedNote(title="", private=True)
    body = text
    meta: dict[str, Any] = {}
    if text.startswith("---"):
        try:
            handler = YAMLHandler()
            block, body = handler.split(text)
            if len(block.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
                raise ValueError("frontmatter block is larger than 16 KB")
            loaded = handler.load(block, Loader=v2.StrictLoader if strict else _NoAliasLoader)
            if loaded is None:
                loaded = {}
            if not isinstance(loaded, dict):
                raise ValueError("frontmatter is not a mapping")
            meta = v2.without_nulls(loaded) if strict else loaded
            body = body.strip("\n")
        except Exception as e:  # broken YAML, non-mapping, odd types: never block indexing
            note.parse_error = f"frontmatter: {type(e).__name__}: {str(e).splitlines()[0][:200]}"
            body = _FRONTMATTER_BLOCK.sub("", text, count=1)
            m = _FRONTMATTER_BLOCK.match(text)
            if strict:
                note.broken = True  # never guess
            elif m and len(m.group(0).encode("utf-8")) <= MAX_FRONTMATTER_BYTES:
                meta = _lenient_meta(m.group(0).split("\n", 1)[1].rsplit("\n---", 1)[0])

    declared_title = _scalar(meta.get("title"))
    if declared_title:
        note.title = declared_title[:MAX_TITLE]
    note.title = note.title[:MAX_TITLE]
    note.slug = slugify(note.title)
    note.type = (_scalar(meta.get("type")) or DEFAULT_TYPE).casefold()[:MAX_TYPE]
    aliases = [a[:MAX_SHORT] for a in _list_field(meta.get("aliases"))]
    note.aliases = _capped(_dedupe(aliases), MAX_ALIASES, "aliases", note)
    tags = [t.lstrip("#").strip().casefold() for t in _list_field(meta.get("tags"))]
    tags = [t for t in tags if t and len(t) <= MAX_TAG_LEN]
    note.tags = _capped(_dedupe(tags), MAX_TAGS, "tags", note)
    note.status = (_scalar(meta.get("status")) or "")[:MAX_SHORT] or None
    note.created = (_scalar(meta.get("created")) or "")[:MAX_SHORT] or None
    note.domain, domain_warning = resolve_domain(path, _scalar(meta.get("domain")))
    if domain_warning:
        note.warnings.append(domain_warning)
    # TASK-231: `domain:` only narrows, so losing it widens. Say when it may have been lost.
    keys = [k for k in meta if str(k).strip().casefold() == "domain"]
    declared = [meta[k] for k in keys if meta[k] not in (None, "")]
    note.domain_unsure = bool(note.parse_error or domain_warning) or bool(
        declared and (keys != ["domain"] or len(_strings(declared[0])) != 1)
    )
    _split_relations(meta, note, top_related=strict)
    if strict:
        fields, warnings = v2.lint(meta, note.type)
        note.maturity, note.volatility = fields.get("maturity"), fields.get("volatility")
        note.verified_at, note.review_after = fields.get("verified_at"), fields.get("review_after")
        note.warnings.extend(warnings)
        # BRAIN-ABSTRACT, enforced here so that nothing downstream can index or embed them otherwise: only what brain_write
        # stamped as the librarian's (any other `abstract:` line is not ours, maybe a Doc's body text), and never in a
        # restricted domain or one that cannot be told. A private note never gets this far.
        # twice the same key: one of the lines is not ours (a Doc's body paragraph after the header), so neither is taken
        keys, _ = v2.abstract_lines(v2.block(text))
        if (
            meta.get("abstract_by") == "librarian"
            and len(keys) == len(set(keys))
            and not note.domain_unsure
            and not in_restricted(note.domain)
        ):
            note.abstract, note.topics, note.abstract_body, note.abstract_problems = (
                v2.abstract_fields(meta)
            )
        note.schema = [
            f"unknown relation key: {kind}"
            for kind in sorted({g.kind for g in note.generic_relations})
        ]

    explicit = _scalar(meta.get("summary"))
    if explicit:
        note.summary = " ".join(explicit.split())[:SUMMARY_EXPLICIT_MAX]
        note.summary_source = "explicit"
    else:
        note.summary = auto_summary(body)
        note.summary_source = "auto" if note.summary else ""

    own = frozenset(normalize_name(n) for n in [note.title, *note.aliases])
    note.links = _capped(extract_links(body, own), MAX_LINKS, "links", note)
    return note

"""The indexer (docs/10 §5, ADR 0004): keeps the graph in sync with the Drive brain folder.

Bootstrap: take the Changes start token FIRST (so nothing is missed), crawl the tree, upsert
every note. Poll: `changes.list` from the saved token; decide "inside the brain?" by walking
`parents` through a folder cache; skip unchanged files by md5; download + parse + upsert one note
per graph transaction; trashed / removed / moved-out -> delete. The page token is persisted ONLY
after the whole batch has committed, so a crash replays the batch (all steps are idempotent).

Pointers only: file bytes are parsed in memory and dropped; nothing but metadata, the 300-char
summary and link structure leaves this module (ADR 0001).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from brain import detectors, proposals, usage
from brain import v2 as frontmatter
from brain.alerts import Alerts
from brain.docs import (
    EXPORT_CAP,
    EXPORT_MARKDOWN,
    EXPORT_PLAIN,
    GOOGLE_DOC_MIME,
    doc_is_private,
    is_too_large,
    normalize_export,
)
from brain.drive import AuthExpired, Change, DriveClient, DriveError, InvalidPageToken
from brain.mcp.access import ALIASES, RESTRICTED
from brain.model import DriveFile, ParsedNote
from brain.parser import (
    MAX_PARSE_BYTES,
    domain_for,
    is_private_head,
    may_hold_restricted,
    normalize_name,
    parse_note,
    slugify,
    title_from_filename,
)
from brain.ports import GraphSink, IndexerRun
from brain.state import FileRow, FolderRow, IndexerState

log = logging.getLogger("brain.indexer")

MAX_ATTEMPTS = 6
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 60.0
HEALTH_MAX_AGE_S = 300.0
MAX_TREE_DEPTH = 64
PRIVATE_FOLDER = "_private"  # a TOP-LEVEL folder with this name (any case) is never indexed
HEAD_BYTES = 16 * 1024  # enough to see the frontmatter flag of an oversize note


class IndexerError(Exception):
    """Configuration or Drive problem the indexer cannot fix by retrying."""


class EventSink(Protocol):
    async def batch_summary(self, created: int, updated: int, deleted: int) -> None:
        """Optional `#brain-updates` post: COUNTS ONLY ("indexer: 3 created, 2 updated, 1
        deleted"). Never titles, paths or drive ids: every hub agent can read that channel, so an
        event must not name what a domain-scoped reader may not see. Must never raise."""
        ...


class NullEvents:
    async def batch_summary(self, created: int, updated: int, deleted: int) -> None:
        return None


def _same_version(prev: FileRow, f: DriveFile) -> bool:
    """md5 for files; Google-native files (Docs) have none, so modifiedTime is their version."""
    return prev.md5 == f.md5 if f.md5 is not None else prev.modified_time == f.modified_time


def safe_error(e: BaseException) -> str:
    """Error text fit for logs and /healthz: no note titles, summaries or paths (drive_id only).
    Our own error types carry safe messages; anything else is reduced to its class name."""
    if isinstance(e, DriveError):
        return f"{type(e).__name__} {e.status} {e.reason}".strip()
    if isinstance(e, IndexerError):
        return f"IndexerError: {e}"
    return type(e).__name__


def _error_kind(parse_error: str) -> str:
    """'frontmatter: ValueError: ...' -> 'frontmatter ValueError' (no document text in logs)."""
    return " ".join(parse_error.split(":")[:2]).strip()


TOMBSTONE_DAYS = 30
BROKEN_PREFIX = (
    "broken frontmatter: "  # the finding's reason (W2-12): fixed words and an error class
)
_MAY_HIDE = re.compile(r"visib|private", re.IGNORECASE)


def may_be_hidden(text: str) -> bool:
    """For a header that does not parse: could it be trying to say the note is private? The whole block (or, never closed, the
    whole text) is searched for the words, however they were written. A false positive only leaves a note out."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return bool(_MAY_HIDE.search(frontmatter.block(text) or text))


def _restricted_folder(path: str) -> bool:
    """Does the note already SIT in a restricted domain (under its old top-level name too)? A header that cannot be read may ask
    for something stricter than that folder, so such a note is not shown at all."""
    top, _, rest = domain_for(path).partition("/")
    domain = ALIASES.get(top, top) + ("/" + rest if rest else "")
    return any(domain == r or domain.startswith(r + "/") for r in RESTRICTED)


def _stripped(f: DriveFile, note: ParsedNote) -> ParsedNote:
    """W2-12: a note whose header does not parse is a bare pointer: title from the file name, domain from the folders, and
    nothing read out of its text."""
    title = title_from_filename(f.name)
    error = (note.parse_error or "frontmatter: ValueError").split(":")[1].strip()
    return ParsedNote(
        title=title,
        slug=slugify(title),
        domain=domain_for(f.path),
        metadata_only=note.metadata_only,
        parse_error=note.parse_error,
        broken=True,
        schema=[BROKEN_PREFIX + error],
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class Health:
    """What GET /healthz reports: red if the last successful poll is older than 5 minutes."""

    clock: Callable[[], float] = time.monotonic
    started: float = 0.0
    last_success: float | None = None
    last_success_at: str | None = None
    last_error: str | None = None
    notes: int = 0

    def __post_init__(self) -> None:
        self.started = self.clock()

    def ok_now(self) -> None:
        self.last_success, self.last_success_at, self.last_error = self.clock(), _now(), None

    def failed(self, err: str) -> None:
        self.last_error = err

    def healthy(self, max_age: float = HEALTH_MAX_AGE_S) -> bool:
        ref = self.last_success if self.last_success is not None else self.started
        return self.last_success is not None and self.clock() - ref < max_age

    def report(self) -> dict[str, Any]:
        age = None if self.last_success is None else round(self.clock() - self.last_success, 1)
        return {
            "healthy": self.healthy(),
            "last_success_at": self.last_success_at,
            "seconds_since_success": age,
            "last_error": self.last_error,
            "notes": self.notes,
        }


class Indexer:
    def __init__(
        self,
        drive: DriveClient,
        graph: GraphSink,
        state: IndexerState,
        root_id: str,
        *,
        poll_interval_s: float = 45.0,
        events: EventSink | None = None,
        alerts: Alerts | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        health: Health | None = None,
        embed: Any = None,
        v2: bool = False,  # BRAIN_INDEXER_V2 (TASK-218)
        detectors: bool = False,  # BRAIN_DETECTORS (TASK-226)
        usage_db: str | None = None,  # brain-mcp's usage log, to forget notes that go away
        proposals_db: str | None = None,  # the proposal store (TASK-246)
    ) -> None:
        self.v2, self.detectors = v2, detectors
        self.usage_db = usage_db
        self.proposals_db = proposals_db
        self.drive, self.graph, self.state, self.root_id = drive, graph, state, root_id
        self.poll_interval_s = poll_interval_s
        self.events = events or NullEvents()
        self.alerts = alerts
        self.sleep = sleep
        self.health = health or Health()
        self.embed = embed  # brain.embed.EmbedStage or None (BRAIN_EMBEDDINGS=off)
        self.folders: dict[str, FolderRow] = {}  # folders inside the brain (incl. the root)
        self._outside: set[str] = set()  # folders known to be outside the brain
        self._run: IndexerRun | None = None
        self._counts: dict[str, int] = {}  # created / updated / deleted since the last _finish

    # ------------------------------------------------------------------------------------
    # Drive calls with backoff
    # ------------------------------------------------------------------------------------
    async def _call(self, fn: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Exponential backoff on 429 / 5xx / rate-limit 403; other errors propagate at once."""
        for attempt in range(MAX_ATTEMPTS):
            try:
                return await fn(*args)
            except InvalidPageToken:
                raise
            except DriveError as e:
                if not e.retryable or attempt == MAX_ATTEMPTS - 1:
                    raise
                delay = min(BACKOFF_CAP_S, max(e.retry_after or 0.0, BACKOFF_BASE_S * 2**attempt))
                log.warning("drive %s %s, retry in %.1fs", e.status, e.reason, delay)
                await self.sleep(delay)
        raise AssertionError("unreachable")

    # ------------------------------------------------------------------------------------
    # paths and the inside-the-brain test
    # ------------------------------------------------------------------------------------
    def _chain_known(self, folder_id: str | None) -> bool:
        """True if every folder from `folder_id` up to the brain root is cached (else `folder_path` is partial)."""
        cur = folder_id
        for _ in range(MAX_TREE_DEPTH):
            if cur == self.root_id:
                return True
            f = self.folders.get(cur) if cur else None
            if f is None:
                return False
            cur = f.parent_id
        return False

    def folder_path(self, folder_id: str | None) -> str:
        """Path of a cached folder under the brain root ('' for the root itself)."""
        names: list[str] = []
        cur = folder_id
        for _ in range(MAX_TREE_DEPTH):
            f = self.folders.get(cur) if cur else None
            if f is None or f.id == self.root_id:
                break
            names.append(f.name)
            cur = f.parent_id
        return "/".join(reversed(names))

    def _children_of(self, folder_id: str) -> list[str]:
        return [f.id for f in self.folders.values() if f.parent_id == folder_id]

    def _subtree(self, folder_id: str) -> list[str]:
        out, stack = [], [folder_id]
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(self._children_of(cur))
        return out

    def _is_private_folder(self, name: str, parent_id: str | None) -> bool:
        return parent_id == self.root_id and name.casefold() == PRIVATE_FOLDER

    async def _is_inside(self, folder_id: str, depth: int = 0) -> bool:
        """True if `folder_id` is the brain root or a descendant. Unknown ancestors are looked
        up once via files.get; results are cached (inside folders enter the folder cache)."""
        if folder_id == self.root_id or folder_id in self.folders:
            return True
        if folder_id in self._outside or depth > MAX_TREE_DEPTH:
            return False
        f = await self._call(self.drive.get_file, folder_id)
        if f is None or f.trashed or not f.is_folder or not f.parents:
            self._outside.add(folder_id)
            return False
        for parent in f.parents:
            if self._is_private_folder(f.name, parent):
                continue  # `_Private/` at the top level: never inside, never even cached
            if await self._is_inside(parent, depth + 1):
                await self._add_folder(f, parent)
                return True
        self._outside.add(folder_id)
        return False

    async def _inside_parent(self, f: DriveFile) -> str | None:
        for p in f.parents:
            if await self._is_inside(p):
                return p
        return None

    async def _add_folder(self, f: DriveFile, parent_id: str | None) -> None:
        row = FolderRow(f.drive_id, f.name, parent_id)
        self.folders[f.drive_id] = row
        self._outside.discard(f.drive_id)
        await self.state.put_folder(row)
        await self.graph.upsert_folder(f.drive_id, f.name, self.folder_path(f.drive_id), parent_id)

    # ------------------------------------------------------------------------------------
    # one file
    # ------------------------------------------------------------------------------------
    async def _index_file(self, f: DriveFile, folder_id: str) -> bool:
        """Parse and upsert one note unless nothing relevant changed. Returns True if upserted.

        Private notes (`visibility: private`) are never indexed: the note is deleted from the
        graph if it was there, and only its drive_id + md5 are kept to skip it next time."""
        assert self._run is not None
        prev = await self.state.get_file(f.drive_id)
        if prev and prev.private and _same_version(prev, f):
            return False  # known private and unchanged: not even a download
        path = (self.folder_path(folder_id) + "/" + f.name).lstrip("/")
        version = f.md5 if f.md5 is not None else f.modified_time
        prev_version = prev and (prev.md5 if f.md5 is not None else prev.modified_time)
        if (
            prev
            and not prev.private
            and prev_version == version
            and prev.name == f.name
            and prev.path == path
        ):
            return False  # md5 unchanged (or, for Google-native files, modifiedTime)
        f.path, f.folder_id = path, folder_id
        # TASK-231: fail closed. The domain comes from the folders (narrowed by frontmatter), so a broken folder
        # chain or content we could not read means the note is not indexed at all.
        if not self._chain_known(folder_id):
            return await self._make_unreadable(f, prev, "folder is not known")
        text: str | None = None
        head_matter: str | None = None  # an oversize note's frontmatter, from the downloaded head
        size = f.size
        if f.mime_type == GOOGLE_DOC_MIME:
            text, error = await self._export_doc(f)
            if error:
                return await self._make_unreadable(f, prev, error)
            if text is None:  # too large to export: metadata only, unless that could widen it
                if may_hold_restricted(path):
                    return await self._make_unreadable(f, prev, "export is too large")
                if prev and prev.private:
                    return await self._make_private(f, prev)
            else:
                if doc_is_private(
                    text
                ):  # `visibility: private` near the top, in any shape (fails closed)
                    return await self._make_private(f, prev)
                size = len(text.encode("utf-8"))  # Docs report no size: the export's own
        elif not f.is_google_native:
            oversize = (f.size or 0) > MAX_PARSE_BYTES
            try:
                data = await self._call(
                    self.drive.download, f.drive_id, *([HEAD_BYTES] if oversize else [])
                )
            except InvalidPageToken:
                raise
            except DriveError as e:
                if e.retryable:
                    raise  # exhausted retries: fail the batch, the token stays put
                return await self._make_unreadable(
                    f, prev, f"download failed: {e.status} {e.reason}"
                )
            head = data.decode("utf-8", errors="replace")
            if is_private_head(head):  # also covers oversize notes (head only) and bad YAML
                return await self._make_private(f, prev)
            if not oversize:
                text = head
            elif frontmatter.unclosed(head):
                return await self._make_unreadable(
                    f, prev, "frontmatter is longer than what is read"
                )
            else:
                head_matter = frontmatter.block(head)
        note = parse_note(text, filename=f.name, path=path, size=size, strict=self.v2)
        if head_matter is not None:  # metadata only, but the declared domain still counts
            top = parse_note(head_matter, filename=f.name, path=path, strict=self.v2)
            note.domain, note.domain_unsure = top.domain, top.domain_unsure
            note.parse_error, note.broken = top.parse_error, top.broken
        if note.private:
            return await self._make_private(f, prev)
        if note.broken:  # v2: never guess what it says
            error = _stripped(f, note).schema[0]
            # fail closed: it may be trying to say "private", or the folder allows it to name a restricted domain
            if may_be_hidden(head_matter or text or "private"):
                return await self._make_unreadable(f, prev, f"{error}; may be private")
            if may_hold_restricted(path) or _restricted_folder(path):
                return await self._make_unreadable(
                    f, prev, f"{error}; domain cannot be determined or is restricted"
                )
            note = _stripped(f, note)
        elif note.domain_unsure and may_hold_restricted(path):
            return await self._make_unreadable(f, prev, "domain cannot be determined")
        marks: tuple[str | None, str | None] = (None, None)
        if self.v2 and text is not None:
            marks = frontmatter.hashes(text)
            indexed = prev if prev and not prev.private else None
            if (
                indexed
                and (indexed.hash_fm, indexed.hash_body) == marks
                and (indexed.name, indexed.path) == (f.name, path)
            ):
                await self.graph.touch_note(f)  # bytes changed, content did not
                await self.state.put_file(
                    replace(indexed, md5=f.md5, modified_time=f.modified_time)
                )
                await self._record_schema(f.drive_id, note)
                return False
        if note.parse_error:
            self._run.errors += 1
            log.warning("drive_id=%s indexed with %s", f.drive_id, _error_kind(note.parse_error))
        if note.metadata_only and f.size and f.size > MAX_PARSE_BYTES:
            log.warning("drive_id=%s over 1 MB: metadata only", f.drive_id)
        await self.graph.upsert_note(f, note)  # one transaction; raises -> batch fails
        key = normalize_name(note.title)
        await self.state.put_file(
            FileRow(
                f.drive_id,
                f.name,
                f.md5,
                f.modified_time,
                folder_id,
                path,
                key,
                hash_fm=marks[0],
                hash_body=marks[1],
                domain=note.domain if self.v2 else None,
            )  # fmt: skip
        )
        if self.v2:
            await self._record_schema(f.drive_id, note)
        else:
            await self.state.resolve_findings("schema", f.drive_id)  # readable again
        self._run.changes += 1
        self._count("updated" if prev and not prev.private else "created")
        twins = await self.state.files_titled(key)
        if len(twins) > 1:
            warning = "duplicate_title: " + ",".join(sorted(twins))  # drive_ids, never titles
            if warning not in self._run.warnings:
                self._run.warnings.append(warning)
        return True

    async def _make_unreadable(self, f: DriveFile, prev: FileRow | None, reason: str) -> bool:
        """Remove the note exactly as a private one (no copy kept, no marker) and record why: the id and fixed words only.
        No version is remembered, so the next change event for the file tries again."""
        assert self._run is not None
        self._run.errors += 1
        log.warning("drive_id=%s not indexed: %s", f.drive_id, reason)
        await self._make_private(f, prev)
        await self.state.put_file(FileRow(f.drive_id, "", None, "", None, "", "", private=True))
        await self.state.add_finding(
            "schema",
            f.drive_id,
            f"{reason}|{f.md5 or f.modified_time}",
            _now(),
            f"{reason}; not indexed",
        )
        return False

    async def _detect(self, changed: bool) -> None:
        """Cheap checks after a batch that changed something; all of them once a day. An idle poll reads nothing.
        A failing check never fails the batch."""
        now = datetime.now(UTC)
        try:
            last = await self.state.get("detectors_full_at")
            full = last is None or (now - datetime.fromisoformat(last)).total_seconds() >= 86400
            if not (full or changed):
                return
            await detectors.run(
                self.graph, self.state, detectors.ALL if full else detectors.CHEAP, now
            )
            if full:
                await self.state.set("detectors_full_at", now.isoformat())
        except Exception as e:  # the graph and the page token are already right: findings are extra
            log.warning("detectors failed: %s", type(e).__name__)

    async def _record_schema(self, drive_id: str, note: Any) -> None:
        """Replace the note's schema findings with what this version of it has."""
        await self.state.resolve_findings("schema", drive_id)
        for message in note.schema:
            # the reason is kept only for the fixed broken-header words; other messages can name keys from the note
            reason = message if message.startswith(BROKEN_PREFIX) else ""
            await self.state.add_finding("schema", drive_id, message, _now(), reason)

    async def _export_doc(self, f: DriveFile) -> tuple[str | None, str | None]:
        """(text, error) for a Google Doc: its text/markdown export, else text/plain, normalised to
        look like an .md note. The export lives only in this call's locals (pointers only, ADR 0001).
        Too large -> (None, None): metadata only. A format Drive refuses falls back; any other
        permanent failure becomes a parse_error; retryable failures propagate (the batch retries)."""
        last: DriveError | None = None
        for mime in (EXPORT_MARKDOWN, EXPORT_PLAIN):
            try:
                data = await self._call(self.drive.export, f.drive_id, mime, EXPORT_CAP)
            except InvalidPageToken:
                raise
            except DriveError as e:
                if e.retryable:
                    raise
                if is_too_large(e):
                    log.warning("drive_id=%s export over the size limit: metadata only", f.drive_id)
                    return None, None
                last = e
                if e.status in (400, 403) and mime == EXPORT_MARKDOWN:
                    continue  # markdown not offered for this Doc: try plain text
                break
            return normalize_export(data.decode("utf-8", errors="replace")), None
        assert last is not None
        return None, f"export failed: {last.status} {last.reason}"

    async def _make_private(self, f: DriveFile, prev: FileRow | None) -> bool:
        """Remove the note from the graph (idempotent) and remember only id + md5."""
        assert self._run is not None
        await self.graph.delete_note(f.drive_id)
        if self.v2:  # never tombstoned
            await self.graph.forget_tombstone(f.drive_id)
        await self._forget_about(f.drive_id)
        await self.state.put_file(
            FileRow(f.drive_id, "", f.md5, f.modified_time, None, "", "", private=True)
        )
        if prev and not prev.private:
            self._run.changes += 1  # it was indexed: now it is gone
            self._count("deleted")
        log.info("drive_id=%s is private: not indexed", f.drive_id)
        return False

    async def _forget_about(self, drive_id: str) -> None:
        """A note that is private, gone or unreadable: no finding and no usage row keeps naming it, whatever the flags (the
        nightly job and brain-mcp write them even when the indexer's own features are off)."""
        await self.state.forget_findings(drive_id)
        if self.proposals_db:  # TASK-246: nor does a proposed change keep fragments of it
            await asyncio.to_thread(proposals.forget_in, self.proposals_db, drive_id)
        if self.usage_db:
            await asyncio.to_thread(usage.forget_in, self.usage_db, drive_id)

    def _count(self, kind: str) -> None:
        self._counts[kind] = self._counts.get(kind, 0) + 1

    async def _forget_file(self, file_id: str, *, trashed: bool = False) -> None:
        prev = await self.state.get_file(file_id)
        if prev is None:
            return
        assert self._run is not None
        if prev.private:  # never indexed: just forget the skip record
            await self._forget_about(file_id)
            await self.state.delete_file(file_id)
            return
        await self._forget_about(file_id)
        if (
            self.v2 and trashed
        ):  # only trash and removal leave a 30-day marker; a move out of the brain does not
            await self.graph.tombstone_note(file_id)
        else:
            await self.graph.delete_note(file_id)  # incoming links become stubs (graph's job)
        await self.state.delete_file(file_id)
        self._run.changes += 1
        self._count("deleted")

    # ------------------------------------------------------------------------------------
    # subtrees
    # ------------------------------------------------------------------------------------
    async def _crawl(self, folder_id: str, seen: set[str] | None = None, depth: int = 0) -> None:
        """Index everything under a folder already in the cache (folders first, then notes)."""
        if depth > MAX_TREE_DEPTH:
            raise IndexerError("brain folder tree is deeper than 64 levels")
        children = await self._call(self.drive.list_children, folder_id)
        subfolders = [
            c for c in children if c.is_folder and not self._is_private_folder(c.name, folder_id)
        ]
        for sub in subfolders:
            await self._add_folder(sub, folder_id)
        for f in children:
            if f.is_folder or f.trashed or not (f.is_markdown or f.is_google_native):
                continue
            if seen is not None:
                seen.add(f.drive_id)
            await self._index_file(f, folder_id)
        for sub in subfolders:
            await self._crawl(sub.drive_id, seen, depth + 1)

    async def _remove_subtree(self, folder_id: str, *, trashed: bool = False) -> None:
        ids = set(self._subtree(folder_id))
        for row in await self.state.all_files():
            if row.folder_id in ids:
                await self._forget_file(row.id, trashed=trashed)
        for fid in sorted(ids, key=lambda i: self.folder_path(i).count("/"), reverse=True):
            await self.graph.delete_folder(fid)
            await self.state.delete_folder(fid)
            self.folders.pop(fid, None)
            if self._run:
                self._run.changes += 1

    # ------------------------------------------------------------------------------------
    # bootstrap
    # ------------------------------------------------------------------------------------
    async def load(self) -> None:
        """Restore the folder cache from indexer.db (drop it if the brain root changed)."""
        if await self.state.get("root_id") not in (None, self.root_id):
            log.warning("brain root changed: resetting indexer state")
            await self.state.reset()
        # Switching BRAIN_INDEXER_V2 either way changes how notes and names are keyed: rebuild (the graph is derived).
        made_by = await self.state.get("indexer_version") or "1"
        if await self.state.get("page_token") and made_by != ("2" if self.v2 else "1"):
            log.warning("indexer version changed: full rebuild")
            await self.state.reset()
        self.folders = {f.id: f for f in await self.state.folders()}

    async def bootstrap(self, *, rebuild: bool = False) -> IndexerRun:
        self._run = run = IndexerRun(uuid.uuid4().hex, "bootstrap", _now())
        self._counts = {}
        await self.graph.ensure_schema()
        if rebuild:
            await self.graph.clear_all()
            if self.embed is not None:
                self.embed.reset()
            await self.state.reset()
            self.folders, self._outside = {}, set()
        token = await self._call(self.drive.get_start_page_token)  # BEFORE the crawl
        root = await self._call(self.drive.get_file, self.root_id)
        if root is None or not root.is_folder or root.trashed:
            raise IndexerError(f"brain root {self.root_id} not found or not a folder")
        self.folders = {self.root_id: FolderRow(self.root_id, root.name, None)}
        await self.state.put_folder(self.folders[self.root_id])
        await self.graph.upsert_folder(self.root_id, root.name, "", None)
        seen: set[str] = set()
        await self._crawl(self.root_id, seen)
        for row in await self.state.all_files():  # known before, gone now (e.g. lost token)
            if row.id not in seen:
                await self._forget_file(row.id)
        await self._finish(run)
        await self.state.set("root_id", self.root_id)
        if self.v2:
            await self.state.set("indexer_version", "2")
        await self.state.set("page_token", token)  # last: only after everything committed
        return run

    async def _finish(self, run: IndexerRun) -> None:
        await self.graph.resolve_stubs()
        if self.v2:
            collisions = (
                await self.graph.isolate_ambiguous()
            )  # after resolving: ambiguous names are never linked
            await self.state.resolve_findings("alias_collision")
            for ids in collisions:
                await self.state.add_finding(
                    "alias_collision", " ".join(ids), " ".join(ids), _now()
                )
            await self.graph.purge_tombstones(TOMBSTONE_DAYS)
        if self.embed is not None:  # never raises, never blocks the batch on Ollama being up
            await self.embed.run()
        if self.detectors:
            await self._detect(bool(self._counts) or run.changes > 0)
        run.finished_at = _now()
        await self.graph.record_run(run)
        self.health.notes = len(await self.state.all_files())
        self.health.ok_now()
        counts, self._counts = self._counts, {}
        if counts:
            await self.events.batch_summary(
                counts.get("created", 0), counts.get("updated", 0), counts.get("deleted", 0)
            )

    # ------------------------------------------------------------------------------------
    # polling
    # ------------------------------------------------------------------------------------
    async def poll_once(self) -> IndexerRun | None:
        token = await self.state.get("page_token")
        if token is None:
            # No saved token: first run, or the state was lost/reset (changed root). The graph may
            # hold notes that Drive no longer has, which a state-less crawl cannot know about, so
            # rebuild from scratch (the graph is derived data).
            return await self.bootstrap(rebuild=True)
        self._run = run = IndexerRun(uuid.uuid4().hex, "poll", _now())
        self._counts = {}
        changes: list[Change] = []
        cursor: str | None = token
        new_token: str | None = None
        try:
            while cursor:
                page = await self._call(self.drive.list_changes, cursor)
                changes.extend(page.changes)
                cursor = page.next_page_token
                if not cursor:
                    new_token = page.new_start_page_token
        except InvalidPageToken:
            log.warning("page token rejected: full rebuild")
            return await self.bootstrap(rebuild=True)
        if new_token is None:
            raise IndexerError("changes.list returned no newStartPageToken")
        await self._apply(changes)
        await self._finish(run)
        await self.state.set("page_token", new_token)  # only after the batch has committed
        return run

    async def _apply(self, changes: list[Change]) -> None:
        """Folders first (moves can bring whole subtrees in or out), then files."""
        folder_changes = [
            c for c in changes if c.file_id in self.folders or (c.file and c.file.is_folder)
        ]
        file_changes = [c for c in changes if c not in folder_changes]
        for c in folder_changes:
            await self._on_folder(c)
        for c in file_changes:
            await self._on_file(c)

    async def _on_folder(self, c: Change) -> None:
        if c.file_id == self.root_id:
            return
        f = c.file
        if c.removed or f is None or f.trashed:
            if c.file_id in self.folders:
                await self._remove_subtree(c.file_id, trashed=True)
            return
        parent = await self._inside_parent(f)
        if parent and self._is_private_folder(f.name, parent):
            parent = None  # a top-level `_Private` folder is treated as outside the brain
        known = self.folders.get(f.drive_id)
        if parent is None:
            if known:
                await self._remove_subtree(f.drive_id)  # moved out of the brain
            else:
                self._outside.add(f.drive_id)
            return
        if known and known.name == f.name and known.parent_id == parent:
            return  # metadata-only change
        # new, moved in, renamed, or moved within: paths (and so domains) of the subtree change
        await self._add_folder(f, parent)
        for sub in self._subtree(f.drive_id):
            if sub != f.drive_id:
                row = self.folders[sub]
                await self.graph.upsert_folder(sub, row.name, self.folder_path(sub), row.parent_id)
        await self._crawl(f.drive_id)  # re-indexes notes whose path changed, skips the rest

    async def _on_file(self, c: Change) -> None:
        f = c.file
        if c.removed or f is None or f.trashed:
            await self._forget_file(c.file_id, trashed=True)
            return
        folder = await self._inside_parent(f)
        if folder is None or not (f.is_markdown or f.is_google_native):
            await self._forget_file(f.drive_id)  # moved out, or no longer a note
            return
        await self._index_file(f, folder)

    # ------------------------------------------------------------------------------------
    # loop
    # ------------------------------------------------------------------------------------
    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        await self.load()
        failures = 0
        while stop is None or not stop.is_set():
            try:
                await self.poll_once()
                if failures and self.alerts:
                    await self.alerts.recovered()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let one bad batch end the service
                failures += 1
                self.health.failed(safe_error(e))
                log.error("poll failed (%d in a row): %s", failures, safe_error(e))
                if self.alerts:
                    if isinstance(e, AuthExpired):
                        await self.alerts.auth_expired()
                    else:
                        await self.alerts.poll_failed(safe_error(e), failures)
            delay = self.poll_interval_s * (2 ** min(failures, 4) if failures else 1)
            await self.sleep(min(delay, 300.0))

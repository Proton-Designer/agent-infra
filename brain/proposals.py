"""TASK-246 (Brain v2 §5): proposals to edit a note, and the one applier. BRAIN_PROPOSALS=1; off = no tools, nothing stored.

An agent that may read a note proposes ONE change to it, against the revision it read. A single writer (the librarian's brain_write
server, which alone holds the write credential; brain-mcp stays read only on Drive) applies it: it takes a lease on the note, reads
the revision again, and writes only if the note is still the one the proposal was made against. Otherwise the proposal is `stale`.
So two agents on one base give one `applied` and one `stale`, never a lost update.

A revision is the note's modifiedTime AND where it is (parents, name): a move need not touch the time. At apply time the note is
looked at again as a reader would: not trashed, inside the Brain, not under the private folder, not marked private, not restricted.

Pointers only: a row holds the change (old/new text, header fields, a new title or folder), size-capped, never the note's body,
and once decided only the name of the change.
The file is a local SQLite db beside the indexer's state db (not Drive). A note that turns private or goes away takes its
proposals with it (the indexer calls `forget_in`)."""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from brain import ace, visibility

OWNER = "ayman"
DEFAULT_WRITER = "librarian"
STATES = ("pending", "applied", "stale", "rejected", "expired")
LEASE_S = 300
NEEDS_OWNER = "waits for Ayman"  # TASK-246: starts the reason of a change to who can see the note
EXPIRE_DAYS = 14
TEXT_CAP = 4000  # each of old_text / new_text: a change, never a note
OPS_CAP = 12_000  # the whole op as stored
PENDING_PER_AUTHOR = 20
OPS = {
    "edit_note": ("old_text", "new_text"),
    "set_frontmatter": ("fields",),
    "rename_note": ("new_title",),
    "move_note": ("new_parent_id",),
}
_ID = re.compile(r"^[0-9a-f]{24}$")
_TS = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z$")
_REV = re.compile(r"^[A-Za-z0-9_\-]{1,200}$")
_NOTE_ID = re.compile(r"^[A-Za-z0-9_\-]{3,80}$")


def _links_on() -> bool:
    from brain import link_suggest  # imports this module

    return link_suggest.enabled()


SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, note_id TEXT NOT NULL, base_modified TEXT NOT NULL, base_revision TEXT, ops TEXT NOT NULL,
  base_parents TEXT NOT NULL, base_name TEXT NOT NULL,
  author TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '', at TEXT NOT NULL,
  decided_at TEXT, decided_by TEXT, owner_ok INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_proposals_state ON proposals(state, at);
CREATE INDEX IF NOT EXISTS idx_proposals_note ON proposals(note_id);
CREATE TABLE IF NOT EXISTS leases (note_id TEXT PRIMARY KEY, holder TEXT NOT NULL, expires_at TEXT NOT NULL);
"""


class ProposalError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"{status}: {message}")
        self.status, self.message = status, message


def enabled() -> bool:
    return os.environ.get("BRAIN_PROPOSALS", "") in ("1", "true", "on")


def writer_id() -> str:
    return os.environ.get("BRAIN_PROPOSALS_WRITER") or DEFAULT_WRITER


def proposals_path(state_path: str) -> str:
    """BRAIN_PROPOSALS_DB, else `proposals.db` beside the indexer's state db."""
    return os.environ.get("BRAIN_PROPOSALS_DB") or str(
        Path(state_path).expanduser().with_name("proposals.db")
    )


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


@contextmanager
def _open(path: str) -> Iterator[sqlite3.Connection]:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(p, os.O_CREAT | os.O_RDWR, 0o600))  # fragments of notes: owner-only
    db = sqlite3.connect(p, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.executescript(SCHEMA)
        with db:
            yield db
    finally:
        db.close()


def check_ops(ops: Any) -> dict[str, Any]:
    """Exactly one change, in the shape brain_write takes, size-capped. One per proposal so applying is all or nothing."""
    if not isinstance(ops, list) or len(ops) != 1 or not isinstance(ops[0], dict):
        raise ProposalError(
            422, "ops: a list with exactly one change (propose the next one after it)"
        )
    op = dict(ops[0])
    name = op.pop("op", None)
    if name == ace.OP and ace.enabled():  # W2-7: bullets added to a playbook, nothing else
        if sorted(op) != ["bullets", "section"]:
            raise ProposalError(422, "add_bullets takes section and bullets")
        try:
            section, bullets = ace.check(op["section"], op["bullets"])
        except ace.AceError as e:
            raise ProposalError(422, str(e)) from None
        return {"op": ace.OP, "section": section, "bullets": bullets}
    if name == "link_notes" and _links_on():  # W2-6: drive ids only, never a title
        ids = op.get("targets")
        if sorted(op) != ["targets"] or not isinstance(ids, list) or not 1 <= len(ids) <= 10:
            raise ProposalError(422, "link_notes takes targets: 1-10 drive ids")
        if not all(isinstance(i, str) and _NOTE_ID.match(i) for i in ids):
            raise ProposalError(422, "targets are drive ids")
        return {"op": name, "targets": list(dict.fromkeys(ids))}
    if name not in OPS or sorted(op) != sorted(OPS[name]):
        shapes = "; ".join(f"{k}({', '.join(v)})" for k, v in OPS.items())
        raise ProposalError(422, f'ops[0]: {{"op": ..., ...}} as one of {shapes}')
    for key, value in op.items():
        if key == "fields":
            if not isinstance(value, dict) or not 1 <= len(value) <= 20:
                raise ProposalError(422, "fields: 1-20 frontmatter keys")
        elif not isinstance(value, str) or (not value and key != "new_text"):
            raise ProposalError(422, f"{key}: text required")
        elif len(value) > TEXT_CAP:
            raise ProposalError(
                422, f"{key}: at most {TEXT_CAP} characters (a change, not the note)"
            )
    out = {"op": name, **op}
    if len(json.dumps(out, ensure_ascii=False)) > OPS_CAP:
        raise ProposalError(422, f"the change is larger than {OPS_CAP} characters")
    return out


def add(
    path: str,
    note_id: str,
    base_modified: str,
    ops: Any,
    author: str,
    *,
    base_parents: list[str],
    base_name: str,
    base_revision: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The CALLER has already checked that `author` may read this note and that it is neither private nor restricted, and passes
    where it is now (parents, name) as it read it."""
    if not _TS.match(base_modified or ""):
        raise ProposalError(422, "base_modified must be the modified_time you read")
    if base_revision is not None and not _REV.match(base_revision):
        raise ProposalError(422, "base_revision is not a revision id")
    op = check_ops(ops)
    stamp = _iso(_now(now))
    pid = secrets.token_hex(12)
    with _open(path) as db:
        _expire(db, _now(now))
        n = db.execute(
            "SELECT COUNT(*) FROM proposals WHERE author=? AND state='pending'", (author,)
        ).fetchone()[0]
        if n >= PENDING_PER_AUTHOR:
            raise ProposalError(429, f"you already have {n} proposals waiting")
        db.execute(
            "INSERT INTO proposals(id, note_id, base_modified, base_revision, ops, author, at, base_parents, base_name)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (pid, note_id, base_modified, base_revision, json.dumps([op], ensure_ascii=False), author, stamp,
             json.dumps(sorted(base_parents)), base_name),
        )  # fmt: skip
    return {"id": pid, "note_id": note_id, "state": "pending"}


# a decided proposal keeps the name of its change and nothing of the note
_BLANKED = "ops=json_array(json_object('op', json_extract(ops, '$[0].op'))), base_name=''"


def _expire(db: sqlite3.Connection, now: datetime) -> None:
    db.execute(
        f"UPDATE proposals SET state='expired', reason='not applied in time', decided_at=?, {_BLANKED}"  # noqa: S608
        " WHERE state='pending' AND at < ?",
        (_iso(now), _iso(now - timedelta(days=EXPIRE_DAYS))),
    )


def _row(r: sqlite3.Row) -> dict[str, Any]:
    ops = json.loads(r["ops"])
    return {
        "id": r["id"],
        "note_id": r["note_id"],
        "base_modified": r["base_modified"],
        "base_revision": r["base_revision"],
        "base_parents": json.loads(r["base_parents"]),
        "base_name": r["base_name"],
        "ops": ops,
        "op": ops[0]["op"],
        "author": r["author"],
        "state": r["state"],
        "reason": r["reason"],
        "at": r["at"],
        "accepted_by_owner": bool(r["owner_ok"]),
    }


def rows(
    path: str, state: str | None = "pending", limit: int = 100, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Newest first for decided states, oldest first (the work order) for pending. [] when nothing was ever proposed."""
    if not Path(path).expanduser().is_file():
        return []
    with _open(path) as db:
        _expire(db, _now(now))
        sql, args = "SELECT * FROM proposals", []
        if state:
            sql, args = sql + " WHERE state=?", [state]
        sql += " ORDER BY at" + ("" if state == "pending" else " DESC") + " LIMIT ?"
        return [_row(r) for r in db.execute(sql, [*args, limit]).fetchall()]


def counts(path: str) -> dict[str, int]:
    if not Path(path).expanduser().is_file():
        return {}
    with _open(path) as db:
        return dict(db.execute("SELECT state, COUNT(*) FROM proposals GROUP BY state").fetchall())


def get(path: str, proposal_id: str) -> dict[str, Any] | None:
    if not _ID.match(proposal_id or "") or not Path(path).expanduser().is_file():
        return None
    with _open(path) as db:
        r = db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        return _row(r) if r else None


def _decide(
    db: sqlite3.Connection, pid: str, state: str, reason: str, who: str, now: datetime
) -> bool:
    cur = db.execute(
        f"UPDATE proposals SET state=?, reason=?, decided_at=?, decided_by=?, {_BLANKED} WHERE id=? AND state='pending'",  # noqa: S608
        (state, reason[:300], _iso(now), who, pid),
    )
    return cur.rowcount == 1


def reject(
    path: str, proposal_id: str, who: str, reason: str = "rejected", now: datetime | None = None
) -> bool:
    """The writer or Ayman only (the caller passes the authenticated identity)."""
    if who not in (writer_id(), OWNER):
        raise ProposalError(403, "only the writer or Ayman reject a proposal")
    if get(path, proposal_id) is None:
        return False
    with _open(path) as db:
        return _decide(db, proposal_id, "rejected", reason, who, _now(now))


def accept(path: str, proposal_id: str) -> bool:
    """Ayman's yes, recorded for the writer (the console cannot write Drive). It still goes through the same checks."""
    if get(path, proposal_id) is None:
        return False
    with _open(path) as db:
        cur = db.execute(
            "UPDATE proposals SET owner_ok=1 WHERE id=? AND state='pending'", (proposal_id,)
        )
        return cur.rowcount == 1


def lease(path: str, note_id: str, holder: str, now: datetime | None = None) -> bool:
    at = _now(now)
    with _open(path) as db:
        db.execute("DELETE FROM leases WHERE note_id=? AND expires_at <= ?", (note_id, _iso(at)))
        cur = db.execute(
            "INSERT OR IGNORE INTO leases(note_id, holder, expires_at) VALUES (?,?,?)",
            (note_id, holder, _iso(at + timedelta(seconds=LEASE_S))),
        )
        return cur.rowcount == 1


def release(path: str, note_id: str, holder: str) -> None:
    with _open(path) as db:
        db.execute("DELETE FROM leases WHERE note_id=? AND holder=?", (note_id, holder))


def forget_in(path: str, note_id: str) -> None:
    """The note is private or gone: nothing keeps fragments of it. Never creates the db."""
    if not Path(path).expanduser().is_file():
        return
    with _open(path) as db:
        db.execute("DELETE FROM proposals WHERE note_id=?", (note_id,))


def _moved(writer: Any, p: dict[str, Any], meta: dict[str, Any]) -> bool:
    """Is it another revision than the one proposed against? Content time, revision id, folder or name."""
    revision = meta.get("headRevisionId")
    return (
        meta.get("modifiedTime") != p["base_modified"]
        or sorted(meta.get("parents") or []) != p["base_parents"]
        or meta.get("name") != p["base_name"]
        or bool(p["base_revision"] and revision and revision != p["base_revision"])
    )


def folder_names(writer: Any, parents: list[str]) -> list[str]:
    """Folder names from the Brain root down to the folder holding something. Refused when there is not exactly one way up."""
    names: list[str] = []
    for _ in range(30):
        if len(parents) != 1:
            break
        if parents[0] == writer.root:
            return names[::-1]
        folder = writer.drive.get(parents[0])
        names.append(str(folder.get("name") or ""))
        parents = list(folder.get("parents") or [])
    raise ProposalError(409, "cannot tell where in the Brain this is")


def _now_in_drive(writer: Any, meta: dict[str, Any], folders: list[str]) -> tuple[str, Any]:
    """(text, what a reader would see) of the note as it is in Drive, were it under `folders`: brain/visibility.py decides,
    as for the indexer. The second is None when it would not be shown."""
    from brain.docs import normalize_export
    from brain.write_mcp import DOC_MIME

    name, mime = str(meta.get("name") or ""), str(meta.get("mimeType") or "")
    doc = mime == DOC_MIME
    text = writer.drive.read_full(meta["id"], mime)
    if doc:
        text = normalize_export(text)
    one, two = visibility.both_ways(text, name=name, folders=folders, doc=doc)
    return text, (two.note if one.shown and two.shown else None)


def _closed(writer: Any, meta: dict[str, Any], folders: list[str]) -> bool:
    """Would a proposal be refused this note if it lay under `folders`? Not shown to readers, or restricted. Anything that
    cannot be read counts as closed (the caller sees the error)."""
    one = _now_in_drive(writer, meta, folders)[1]
    return one is None or visibility.restricted(one.domain)


def _seen_now(writer: Any, note_id: str) -> tuple[dict[str, Any], str, Any] | None:
    """(meta, text, parsed) of a note as it is in Drive at this moment, or None when a proposal may not name or touch it: gone,
    in the trash, outside the Brain, not shown to readers, restricted, or with a header that does not parse."""
    try:
        meta = writer._guarded(note_id)  # noqa: SLF001
        folders = folder_names(writer, list(meta.get("parents") or []))
        text, note = _now_in_drive(writer, meta, folders)
    except Exception:  # noqa: BLE001  whatever cannot be looked at is not shown
        return None
    if note is None or note.broken or visibility.restricted(note.domain):
        return None
    return meta, text, note


class _Unnameable(Exception):
    """A link that may not be written (the message holds no title and no id)."""


def _link(writer: Any, note_id: str, targets: list[str]) -> None:
    """W2-6: both ends are looked at again, now: only a note that every reader of the source may see is named, by the title it
    has at this moment."""
    from brain import link_suggest
    from brain.parser import frontmatter_value

    source = _seen_now(writer, note_id)
    if source is None:
        raise _Unnameable("the note is private or restricted now")
    meta, text, note = source
    titles: list[str] = []
    for target in targets:
        other = _seen_now(writer, target)
        if other is None or not link_suggest.may_name(note.domain, other[2].domain):
            raise _Unnameable("a linked note is no longer visible to this note's readers")
        if not link_suggest.linkable(other[2].title):
            raise _Unnameable("a linked note's title cannot be written as a link")
        titles.append(other[2].title)
    current = frontmatter_value(text, link_suggest.FIELD)
    values = link_suggest.merged(current, titles)
    if values is None:
        raise _Unnameable(
            f"{link_suggest.FIELD} is written in a way that would not survive: add by hand"
        )
    if values != ([current] if isinstance(current, str) else current or []):
        writer.set_frontmatter(note_id, {link_suggest.FIELD: values}, str(meta.get("modifiedTime")))


def _time_moved(writer: Any, note_id: str, meta: dict[str, Any]) -> bool:
    try:
        return writer.drive.get(note_id).get("modifiedTime") != meta.get("modifiedTime")
    except Exception:  # noqa: BLE001
        return False


def _changed_under_us(writer: Any, p: dict[str, Any]) -> bool:
    """False when the note cannot be read at all (that refusal stands as it is)."""
    try:
        return _moved(writer, p, writer.drive.get(p["note_id"]))
    except Exception:  # noqa: BLE001
        return False


def apply(
    path: str, writer: Any, proposal_id: str, actor: str, now: datetime | None = None
) -> dict[str, Any]:
    """Apply one pending proposal through brain_write's own guarded methods. Blocking (the caller uses a thread).
    `actor` is the identity of the process or person applying, never something taken from the proposal."""
    from brain import write_guard
    from brain.write_mcp import NeedsOwner, WriteRefused

    if actor not in (writer_id(), OWNER):
        raise ProposalError(403, "only the single writer (or Ayman) applies a proposal")
    p = get(path, proposal_id)
    if p is None:
        raise ProposalError(404, "no such proposal")
    if p["state"] != "pending":
        raise ProposalError(409, f"the proposal is already {p['state']}")
    holder = f"{actor}:{secrets.token_hex(6)}"
    if not lease(path, p["note_id"], holder, now):
        raise ProposalError(409, "another apply holds the lease on this note: try again later")

    def end(state: str, reason: str = "") -> dict[str, Any]:
        with _open(path) as db:
            _decide(db, proposal_id, state, reason, actor, _now(now))
        return {"id": proposal_id, "note_id": p["note_id"], "state": state, "reason": reason}

    token = write_guard.ACCEPTED.set(False)
    try:
        fresh = get(path, proposal_id)  # decided while we waited for the lease?
        if fresh is None or fresh["state"] != "pending":
            raise ProposalError(409, "the proposal was already decided")
        # his yes counts for a change of audience only when he gave it after the proposal said what would change
        write_guard.ACCEPTED.set(
            fresh["accepted_by_owner"] and fresh["reason"].startswith(NEEDS_OWNER)
        )
        note, base = p["note_id"], p["base_modified"]
        try:
            meta = writer._guarded(note)  # noqa: SLF001  inside Atlas, not trashed, not a folder
            # added bullets compose with whatever was written meanwhile; the note must only still be where it was
            delta = p["op"] == ace.OP
            if delta and (
                sorted(meta.get("parents") or []) != p["base_parents"]
                or meta.get("name") != p["base_name"]
            ):
                return end("stale", "note moved or renamed")
            if not delta and _moved(writer, p, meta):
                return end("stale", "note changed")
            # looked at again, now, under the lease: it may have been closed without its time moving
            if _closed(writer, meta, folder_names(writer, list(meta.get("parents") or []))):
                return end("rejected", "the note is private or restricted now")
            op = p["ops"][0]
            if op["op"] == ace.OP:
                if not ace.enabled():
                    raise ProposalError(409, "playbook updates are off (BRAIN_ACE)")
                writer.append_bullets(
                    note, op["section"], op["bullets"], str(meta.get("modifiedTime"))
                )
            elif op["op"] == "link_notes":
                if not _links_on():
                    raise ProposalError(409, "link suggestions are off (BRAIN_LINK_SUGGEST)")
                try:
                    _link(writer, note, op["targets"])
                except _Unnameable as e:
                    return end("rejected", str(e))
            elif op["op"] == "edit_note":
                writer.edit_note(note, op["old_text"], op["new_text"], base)
            elif op["op"] == "set_frontmatter":
                writer.set_frontmatter(note, op["fields"], base)
            elif op["op"] == "rename_note":
                writer.rename_note(note, op["new_title"])
            else:
                writer.move_note(note, op["new_parent_id"])
        except NeedsOwner as e:
            if _changed_under_us(writer, p):
                return end("stale", "note changed")
            reason = f"{NEEDS_OWNER}: {e}"[:300]
            with _open(
                path
            ) as db:  # still pending; an earlier yes was given without this in front of him
                db.execute(
                    "UPDATE proposals SET reason=?, owner_ok=0 WHERE id=? AND state='pending'",
                    (reason, proposal_id),
                )
            return {
                "id": proposal_id,
                "note_id": p["note_id"],
                "state": "pending",
                "reason": reason,
            }
        except WriteRefused as e:
            if p["op"] == ace.OP and _time_moved(
                writer, note, meta
            ):  # raced: the same bullets still apply next time
                return {
                    "id": proposal_id,
                    "note_id": p["note_id"],
                    "state": "pending",
                    "reason": "note changed: apply again",
                }
            # whose fault is asked of the NOTE, not of the refusal's words (guards add their own, TASK-245)
            if _changed_under_us(writer, p):
                return end("stale", "note changed")  # it moved between our read and the write
            return end("rejected", str(e))
        return end("applied")
    finally:
        write_guard.ACCEPTED.reset(token)
        release(path, p["note_id"], holder)

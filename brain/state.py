"""indexer.db: the indexer's own small SQLite state (docs/10 §5).

Holds the Drive page token, the folder cache and one row per indexed file (md5, name, path), so
the indexer can skip unchanged files and walk `parents` without asking Drive. It contains no note
content and is not a backup target: losing it only forces a rebuild.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS folders (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, parent_id TEXT);
CREATE TABLE IF NOT EXISTS files (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, md5 TEXT, modified_time TEXT,
  folder_id TEXT, path TEXT NOT NULL, title_key TEXT NOT NULL,
  private INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_files_folder ON files(folder_id);
CREATE INDEX IF NOT EXISTS idx_files_title ON files(title_key);
CREATE TABLE IF NOT EXISTS findings (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, note TEXT NOT NULL, evidence_hash TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open', first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '');  -- fixed words chosen by the indexer, never text from a note
CREATE INDEX IF NOT EXISTS idx_findings_note ON findings(note, kind);
-- TASK-239: one row of health numbers per day (JSON, numbers and ids only); a rebuild keeps it
CREATE TABLE IF NOT EXISTS scorecard (day TEXT PRIMARY KEY, data TEXT NOT NULL);
"""


def _finding_id(kind: str, note: str, evidence_hash: str) -> str:
    return hashlib.sha256(f"{kind}|{note}|{evidence_hash}".encode()).hexdigest()[:24]


@dataclass(frozen=True)
class FolderRow:
    id: str
    name: str
    parent_id: str | None


@dataclass(frozen=True)
class FileRow:
    id: str
    name: str
    md5: str | None
    modified_time: str | None
    folder_id: str | None
    path: str
    title_key: str
    private: bool = False  # a private note keeps only id + md5 (+ modifiedTime) here
    # indexer v2 only: hashes of the two halves of the note (no text), and the domain it was indexed under
    hash_fm: str | None = None
    hash_body: str | None = None
    domain: str | None = None


class IndexerState:
    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn

    @classmethod
    async def open(cls, path: str) -> IndexerState:
        if path != ":memory:":  # file names and paths live here: owner-only, born 0600
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
            os.chmod(path, 0o600)
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        await conn.executescript(SCHEMA)
        async with conn.execute("PRAGMA table_info(files)") as cur:
            cols = {r["name"] for r in await cur.fetchall()}
        if "private" not in cols:  # state db from before private notes existed
            await conn.execute("ALTER TABLE files ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
        for column in ("hash_fm", "hash_body", "domain"):
            if column not in cols:
                await conn.execute(f"ALTER TABLE files ADD COLUMN {column} TEXT")  # fixed names
        await conn.commit()
        return cls(conn)

    async def close(self) -> None:
        await self.conn.close()

    # ---- key/value -----------------------------------------------------------------------
    async def get(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
        return row["value"] if row else None

    async def set(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await self.conn.commit()

    async def reset(self) -> None:
        for table in ("kv", "folders", "files"):
            await self.conn.execute(f"DELETE FROM {table}")  # fixed table names, no user input
        # a rebuild forgets what it can find again, never what a person dismissed
        await self.conn.execute("DELETE FROM findings WHERE state != 'dismissed'")
        await self.conn.commit()

    # ---- folders -------------------------------------------------------------------------
    async def folders(self) -> list[FolderRow]:
        async with self.conn.execute("SELECT id, name, parent_id FROM folders") as cur:
            return [FolderRow(r["id"], r["name"], r["parent_id"]) for r in await cur.fetchall()]

    async def put_folder(self, f: FolderRow) -> None:
        await self.conn.execute(
            "INSERT INTO folders(id, name, parent_id) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE"
            " SET name=excluded.name, parent_id=excluded.parent_id",
            (f.id, f.name, f.parent_id),
        )
        await self.conn.commit()

    async def delete_folder(self, folder_id: str) -> None:
        await self.conn.execute("DELETE FROM folders WHERE id=?", (folder_id,))
        await self.conn.commit()

    # ---- files ---------------------------------------------------------------------------
    @staticmethod
    def _file(r: aiosqlite.Row) -> FileRow:
        return FileRow(
            r["id"],
            r["name"],
            r["md5"],
            r["modified_time"],
            r["folder_id"],
            r["path"],
            r["title_key"],
            bool(r["private"]),
            r["hash_fm"],
            r["hash_body"],
            r["domain"],
        )

    async def get_file(self, file_id: str) -> FileRow | None:
        async with self.conn.execute("SELECT * FROM files WHERE id=?", (file_id,)) as cur:
            row = await cur.fetchone()
        return self._file(row) if row else None

    async def all_files(self) -> list[FileRow]:
        async with self.conn.execute("SELECT * FROM files") as cur:
            return [self._file(r) for r in await cur.fetchall()]

    async def put_file(self, f: FileRow) -> None:
        await self.conn.execute(
            "INSERT INTO files(id, name, md5, modified_time, folder_id, path, title_key, private, hash_fm, hash_body, domain)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,"
            " hash_fm=excluded.hash_fm, hash_body=excluded.hash_body, domain=excluded.domain,"
            " md5=excluded.md5, modified_time=excluded.modified_time,"
            " folder_id=excluded.folder_id, path=excluded.path, title_key=excluded.title_key,"
            " private=excluded.private",
            (
                f.id,
                f.name,
                f.md5,
                f.modified_time,
                f.folder_id,
                f.path,
                f.title_key,
                int(f.private),
                f.hash_fm,
                f.hash_body,
                f.domain,
            ),
        )
        await self.conn.commit()

    async def delete_file(self, file_id: str) -> None:
        await self.conn.execute("DELETE FROM files WHERE id=?", (file_id,))
        await self.conn.commit()

    async def files_titled(self, title_key: str) -> list[str]:
        async with self.conn.execute("SELECT id FROM files WHERE title_key=?", (title_key,)) as cur:
            return [r["id"] for r in await cur.fetchall()]

    # ---- findings (indexer v2) -------------------------------------------------------------
    async def add_finding(
        self, kind: str, note: str, evidence: str, now: str, reason: str = ""
    ) -> None:
        """`note` is a drive id (or several, space separated); only a hash of the evidence is kept."""
        digest = hashlib.sha256(evidence.encode()).hexdigest()
        key = _finding_id(kind, note, digest)
        await self.conn.execute(
            "INSERT INTO findings(id, kind, note, evidence_hash, first_seen, last_seen, reason) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET last_seen=excluded.last_seen,"
            " state=CASE WHEN findings.state='resolved' THEN 'open' ELSE findings.state END",
            (key, kind, note, digest, now, now, reason),
        )
        await self.conn.commit()

    async def resolve_findings(self, kind: str, note: str | None = None) -> None:
        sql, args = "UPDATE findings SET state='resolved' WHERE kind=? AND state='open'", [kind]
        if note is not None:
            sql, args = sql + " AND note=?", [kind, note]
        await self.conn.execute(sql, args)
        await self.conn.commit()

    async def forget_findings(self, drive_id: str) -> None:
        """The note is private now: no finding keeps pointing at it."""
        await self.conn.execute(
            "DELETE FROM findings WHERE instr(' ' || note || ' ', ' ' || ? || ' ')", (drive_id,)
        )
        await self.conn.commit()

    async def findings(self, state: str = "open") -> list[dict[str, str]]:
        async with self.conn.execute(
            "SELECT * FROM findings WHERE state=? ORDER BY kind, note", (state,)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def sync_findings(self, kind: str, found: list[tuple[str, str]], now: str) -> None:
        """`found` = (note ids, evidence) of every current hit of this check: add or refresh them, resolve the open rest."""
        seen = []
        for note, evidence in found:
            await self.add_finding(kind, note, evidence, now)
            seen.append(_finding_id(kind, note, hashlib.sha256(evidence.encode()).hexdigest()))
        marks = ",".join("?" * len(seen))
        extra = f" AND id NOT IN ({marks})" if seen else ""  # only question marks are formatted in
        await self.conn.execute(
            f"UPDATE findings SET state='resolved' WHERE kind=? AND state='open'{extra}",
            (kind, *seen),
        )  # noqa: S608
        await self.conn.commit()

    async def put_scorecard(self, day: str, row: dict[str, Any]) -> None:
        await self.conn.execute(
            "INSERT INTO scorecard(day, data) VALUES (?,?) ON CONFLICT(day) DO UPDATE SET data=excluded.data",
            (day, json.dumps(row)),
        )
        await self.conn.commit()

    async def scorecards(self, limit: int) -> list[dict[str, Any]]:
        """The newest `limit` rows, oldest first."""
        async with self.conn.execute(
            "SELECT data FROM scorecard ORDER BY day DESC LIMIT ?", (limit,)
        ) as cur:
            return [json.loads(r["data"]) for r in await cur.fetchall()][::-1]

    async def dismiss_finding(self, finding_id: str) -> bool:
        cur = await self.conn.execute(
            "UPDATE findings SET state='dismissed' WHERE id=? AND state!='resolved'", (finding_id,)
        )
        await self.conn.commit()
        return cur.rowcount == 1

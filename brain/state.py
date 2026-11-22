"""indexer.db: the indexer's own small SQLite state (docs/10 §5).

Holds the Drive page token, the folder cache and one row per indexed file (md5, name, path), so
the indexer can skip unchanged files and walk `parents` without asking Drive. It contains no note
content and is not a backup target: losing it only forces a rebuild.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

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
"""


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
            "INSERT INTO files(id, name, md5, modified_time, folder_id, path, title_key, private)"
            " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,"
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
            ),
        )
        await self.conn.commit()

    async def delete_file(self, file_id: str) -> None:
        await self.conn.execute("DELETE FROM files WHERE id=?", (file_id,))
        await self.conn.commit()

    async def files_titled(self, title_key: str) -> list[str]:
        async with self.conn.execute("SELECT id FROM files WHERE title_key=?", (title_key,)) as cur:
            return [r["id"] for r in await cur.fetchall()]

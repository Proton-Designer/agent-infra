"""Can older code run on a migration (ops/schema_step.py)?"""

from __future__ import annotations

from pathlib import Path

import pytest

from ops.schema_step import in_the_way

ROOT = Path(__file__).resolve().parents[2] / "hub" / "db" / "migrations"


@pytest.mark.parametrize(
    "sql,why",
    [
        ("CREATE TABLE a (x TEXT); CREATE INDEX i ON a(x);", ""),
        ("CREATE TABLE a (x TEXT UNIQUE);\nCREATE UNIQUE INDEX i ON a(x);\nINSERT INTO a VALUES ('1;2');", ""),
        ("ALTER TABLE a ADD COLUMN y TEXT", ""),
        ("ALTER TABLE a ADD COLUMN y INT NOT NULL DEFAULT 0", ""),
        ("INSERT OR IGNORE INTO hub_state(key) VALUES ('x')", ""),
        ("-- DROP TABLE a;\n/* DROP TABLE b; */ CREATE TABLE c (x)", ""),
        ("DROP TABLE a", "drop table a"),
        ("CREATE TABLE a (x DEFAULT '--'); DROP TABLE b", "drop table b"),
        ("-- it doesn't matter\nDROP TABLE b; -- isn't it", "drop table b"),
        ("CREATE TABLE a (x); DROP TABLE b", "drop table b"),
        ("CREATE UNIQUE INDEX i ON older(x)", "create unique index"),
        ("INSERT INTO older VALUES (1)", "insert into older"),
        ("UPDATE a SET x=1", "update a set"),
        ("ALTER TABLE a RENAME TO b", "alter table a"),
        ("ALTER TABLE a DROP COLUMN x", "alter table a"),
        ("ALTER TABLE a ADD COLUMN y TEXT NOT NULL", "a new column that must be filled"),
        ("CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; END", "create trigger t"),
        ("-- Old code: ok, it never reads it\nDROP TABLE a", ""),
        ("-- old code: breaks (reads the column)\nALTER TABLE a ADD COLUMN y TEXT", "reads the column"),
    ],
)  # fmt: skip
def test_only_what_adds_is_called_safe(sql, why):
    assert in_the_way(sql) == why


@pytest.mark.guard
def test_on_the_repos_own_migrations():
    said = {p.name[:3]: in_the_way(p.read_text()) for p in ROOT.glob("*.sql")}
    assert said["091"] == said["092"] == said["086"] == said["088"] == ""
    assert said["047"] == "drop table rules" and said["022"]

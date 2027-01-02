"""VALUES (item 35): every stored value has a line that says its source and its age; an old one is said, never shown as current."""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub import values
from hub.db.conn import Database
from hub.db.migrate import migrate

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
async def db(tmp_path):
    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate(db)
    yield db
    await db.close()  # left open, its threads keep the test run from ending


def code_keys() -> dict[str, str]:
    """Every hub_state key the code names: a constant called *KEY*, or written out in the SQL. {key: file}"""
    found: dict[str, str] = {}
    for path in sorted((ROOT / "hub").rglob("*.py")):
        src = path.read_text()
        if "hub_state" not in src or path.name == "values.py":
            continue
        for node in ast.parse(src).body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    pairs = list(zip(target.elts, node.value.elts, strict=False))
                else:
                    pairs = [(target, node.value)]
                for name, value in pairs:
                    if (
                        isinstance(name, ast.Name)
                        and "KEY" in name.id
                        and "KEYCHAIN" not in name.id
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    ):
                        found[value.value] = path.name
        for text in re.findall(
            r"hub_state[^\"]{0,40}WHERE key\s*(?:=|LIKE)\s*'([a-z][\w.:-]*)%?'", src
        ):
            found[text] = path.name
    return found


@pytest.mark.guard
async def test_every_table_has_one_line(db):
    rows = await db.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    tables = {r["name"] for r in rows} - {"schema_migrations", "hub_state"}
    listed = [t for v in values.VALUES for t in v.tables]
    assert sorted(tables - set(listed)) == [], "a new table: give it a line in hub/values.py"
    assert sorted(set(listed) - tables) == [], "a line for a table that is not there"
    assert len(listed) == len(set(listed)), "a table in two lines"


@pytest.mark.guard
def test_every_key_in_the_code_has_a_line():
    keys = code_keys()
    assert len(keys) > 60
    missing = {k: f for k, f in keys.items() if values.entry(k) is None}
    assert missing == {}, "a new hub_state key: give it a line in hub/values.py"


@pytest.mark.guard
def test_names_built_from_a_key_and_an_agent_have_a_line_too():
    built = re.compile(r'f"\{(?:[a-z_]+\.)?([A-Z_]*(?:KEY|SHOWN)[A-Z_]*)\}:')
    names = {m for p in (ROOT / "hub").rglob("*.py") for m in built.findall(p.read_text())}
    consts = {}
    for p in (ROOT / "hub").rglob("*.py"):
        consts.update(re.findall(r'^([A-Z_]+) = "([^"]+)"', p.read_text(), re.M))
        for left, right in re.findall(r'^([A-Z_, ]+) = ((?:"[^"]*"(?:, )?)+)', p.read_text(), re.M):
            consts.update(zip(left.split(", "), re.findall(r'"([^"]*)"', right), strict=False))
    consts["SHOWN"] = "displayed"  # written over three lines in delivery/received.py
    assert names >= {"BUNDLE_KEY", "WINDOW_KEY"}
    for name in names:
        assert values.entry(f"{consts[name]}:someone"), f"{name}: give {consts[name]}: a line"


def test_a_line_says_what_it_must():
    for v in values.VALUES:
        assert v.kind in values.KINDS and v.source and v.name, v
        if v.kind == "reading":
            assert v.max_age and v.says, f"{v.name}: a reading needs a limit and words"
        else:
            assert v.max_age is None and not v.told, v.name


async def test_an_old_reading_is_said_and_a_fresh_or_switched_off_one_is_not(db):
    now = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    state = SimpleNamespace(settings=SimpleNamespace(pipeline_truth=False))
    long_ago = now - timedelta(days=3)

    async def put(key: str, at: datetime) -> None:
        async with db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,'x',?)"
                " ON CONFLICT(key) DO UPDATE SET updated_at=excluded.updated_at",
                (key, at.isoformat()),
            )

    assert await values.panel_words(db, state, now, long_ago) == ""  # never written: nothing is old
    await put("vitals_swept", now - timedelta(minutes=5))
    await put("pipeline_truth", now - timedelta(days=1))  # its switch is off
    assert await values.panel_words(db, state, now, long_ago) == ""
    await put("vitals_swept", now - timedelta(hours=5))
    said = await values.panel_words(db, state, now, long_ago)
    assert said == "not up to date: the look at the machines (5 h old: unknown)"
    # the hub has only just come back: nothing is old yet
    assert await values.panel_words(db, state, now, now - timedelta(minutes=2)) == ""
    state.settings.pipeline_truth = True
    assert "the board may be behind git" in await values.panel_words(db, state, now, long_ago)
    await put("made_up_value", now)
    assert "nobody listed (made_up_value)" in await values.panel_words(db, state, now, long_ago)


FIXED_NAMES = re.compile(
    r"^(jarvis-orch|jarvis|librarian|mini-worker|spectre|malachi|instinct|duet-persona|hub-cloud|agent-hub|mac-mini|mini)$"
    r"|^(America|Europe|Asia)/|^claude-(opus|sonnet|haiku|fable)-|/Users/|^gemma|^qwen|^llama"
    r"|\.ts\.net|^(?i:macbook|macbook-pro|mbp)$"  # his own address; a machine of his
    r"|^(agent-hub(-\d+)?|tenure-company-brain|ulm)-(lead|eng|engineer)(-?\d+)*$"  # a member of one of his teams
)


def test_the_guard_knows_an_address_a_machine_and_a_member_when_it_sees_one():
    for planted in (
        "https://other.tail1.ts.net/x",
        "agent-hub-eng1",
        "agent-hub-2-engineer-1",
        "macbook",
    ):
        assert FIXED_NAMES.search(planted), planted
    for words in ("team-lead", "lead", "macbook-node", "MacBook: Claude Code sessions"):
        assert not FIXED_NAMES.search(words), words


@pytest.mark.guard
def test_a_value_written_into_the_code_is_listed_with_its_reason():
    used, missing = set(), []
    for path in sorted((ROOT / "hub").rglob("*.py")):
        name = path.relative_to(ROOT / "hub").as_posix()
        if name == "values.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if not FIXED_NAMES.search(node.value):
                continue
            hits = [
                n
                for n, (text, files, _, _) in enumerate(values.FIXED)
                if (node.value == text or (text.endswith("/") and text in node.value))
                and any(name == f or (f.endswith("/") and name.startswith(f)) for f in files)
            ]
            used.update(hits)
            if not hits:
                missing.append(f"{name}:{node.lineno} {node.value[:40]}")
    assert missing == [], "a fixed value: make it a setting, derive it, or list it in hub/values.py"
    assert [values.FIXED[n][0] for n in range(len(values.FIXED)) if n not in used] == []
    assert all(kind in ("setting", "kept") and why for _, _, kind, why in values.FIXED)

"""SCRIPTS P0: per-card cost from transcripts and hub.db, and the repeated tool-call shapes."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub import cost

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
CARD, OTHER, BRANCHED = "01CARD", "01OTHER", "01BRANCH"
SECRET = "hunter2-very-secret"


def hub_db(path: Path) -> Path:
    db = sqlite3.connect(path)
    with db:
        db.execute(
            "CREATE TABLE tasks (message_id TEXT, assignee_id TEXT, title TEXT, team_id TEXT)"
        )
        db.execute("CREATE TABLE messages (kind TEXT, data TEXT, created_at TEXT)")
        db.execute("CREATE TABLE card_branches (repo TEXT, branch TEXT, task_id TEXT)")
        for card, who in ((CARD, "team-eng2"), (OTHER, "team-eng2"), (BRANCHED, "team-eng1")):
            db.execute("INSERT INTO tasks VALUES (?,?,?, 't')", (card, who, f"title of {card}"))
        for card, state, at in (
            (CARD, "working", "10:00"), (OTHER, "working", "11:00"), (OTHER, "review", "11:10"),
        ):  # fmt: skip
            db.execute(
                "INSERT INTO messages VALUES ('task_update', ?, ?)",
                (json.dumps({"task": card, "state": state}), f"2026-11-30T{at}:00.000Z"),
            )
        db.execute("INSERT INTO card_branches VALUES ('/r', 'eng2-x', ?)", (BRANCHED,))
    db.close()
    return path


def line(
    call: str, at: str, *tools: tuple[str, dict[str, Any]], branch: str = "main", **usage: int
) -> str:
    content = [
        {"type": "tool_use", "id": f"{call}-{name}-{i}", "name": name, "input": given}
        for i, (name, given) in enumerate(tools)
    ]
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": f"2026-11-30T{at}:00.000Z",
            "gitBranch": branch,
            "cwd": "/r",
            "message": {"id": call, "content": content, "usage": usage or {"input_tokens": 1}},
        }
    )


def identity(agent: str) -> str:
    return json.dumps(
        {
            "type": "attachment",
            "attachment": {
                "type": "hook_additional_context",
                "content": f"You are hub agent `{agent}` on the Agent Hub",
            },
        }
    )


def transcript(root: Path, session: str, *lines: str) -> None:
    folder = root / "-r"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.jsonl").write_text("\n".join(lines) + "\nnot json\n")


def collected(tmp_path: Path) -> tuple[sqlite3.Connection, dict[str, int], Path, Path]:
    db, root = hub_db(tmp_path / "hub.db"), tmp_path / "projects"
    bash = ("Bash", {"command": f"cd /r && TOKEN={SECRET} git push origin {SECRET}"})
    transcript(
        root,
        "s1",
        identity("cc-old-1"),
        identity("team-eng2"),
        line("m0", "09:00", branch="main", input_tokens=7),  # before any card was in progress
        line("m1", "10:01", bash, input_tokens=10, output_tokens=1),
        # the same call again, one line per content block, usage repeated and complete on the last
        line("m1", "10:01", ("mcp__hub__send", {"body": SECRET}), input_tokens=10, output_tokens=5),
        line("m2", "10:05", cache_read_input_tokens=100, cache_creation_input_tokens=20),
        line("m3", "11:05", input_tokens=3),  # OTHER was started later: it has this one
        line(
            "w1", "11:15", input_tokens=2
        ),  # CARD is still in progress: it, not the one just handed in
        line("m4", "11:30", input_tokens=4),  # OTHER is in review: back to CARD
        line("m5", "11:31", branch="eng2-x", input_tokens=9),  # a bound branch wins
    )
    store = cost.open_store(tmp_path / "cost" / "costs.db")
    got = cost.collect(store, db, root, 7, NOW)
    return store, got, db, root


def test_each_call_counts_once_on_the_card_it_belonged_to(tmp_path):
    store, got, db, root = collected(tmp_path)
    assert got == {"sessions": 1, "calls": 7, "on_a_card": 6}
    mine = cost.card_cost(store, CARD)
    assert mine is not None
    assert (
        mine["turns"],
        mine["input"],
        mine["output"],
        mine["cache_read"],
        mine["cache_write"],
    ) == (4, 16, 5, 100, 20)
    assert (
        mine["agents"] == ["team-eng2"] and mine["active_s"] == 240
    )  # the 85-minute silence is not work
    assert cost.card_cost(store, OTHER)["input"] == 3  # type: ignore[index]
    assert cost.card_cost(store, BRANCHED)["input"] == 9  # type: ignore[index]
    assert cost.card_cost(store, "01NONE") is None
    assert cost.collect(store, db, root, 7, NOW) == got  # again: nothing doubles
    assert cost.card_cost(store, CARD) == mine
    (root / "-r" / "s1.jsonl").unlink()  # the transcript is pruned: what was recorded stays
    cost.collect(store, db, root, 7, NOW)
    assert cost.card_cost(store, CARD) == mine
    table = cost.cards_table(store, cost.read_board(db).titles, datetime(2026, 11, 24, tzinfo=UTC))
    assert f"title of {CARD}" in table and "(no card)" in table


def test_no_argument_path_or_text_reaches_the_store(tmp_path):
    store, _, _, _ = collected(tmp_path)
    tools = [t for (row,) in store.execute("SELECT tools FROM calls") for t in json.loads(row)]
    assert sorted(tools) == ["Bash:git push", "mcp__hub__send"]
    assert SECRET not in "\n".join(store.iterdump())


def test_shell_words():
    for command, word in {
        "cd /a/b && .venv/bin/python -m pytest -q tests": "python pytest",
        "FOO='x y' make check": "make check",
        "/usr/bin/sqlite3 -readonly db 'select 1'": "sqlite3",
        "git -C /secret/path log --oneline": "git log",
        "$(boom) now": "other",
        "TOKEN=$(echo hunter2secret ) curl x": "other",
        "TOKEN=`cat secretfile` curl x": "other",
        "git -C clientfolder log": "git log",
        "make -C secretproject check": "make check",
        "npm -w internalpkg test": "npm test",
        "docker -H prodhost ps": "docker ps",
        "git clientfolder": "git",
        "python -m secretmodule": "python",
        "mysecrettool --go": "other",
        "": "other",
    }.items():
        assert cost.shell_word(command) == word, command


def test_repeated_shapes_are_ranked_by_tokens_and_listed_once(tmp_path):
    root = tmp_path / "projects"
    db = hub_db(tmp_path / "hub.db")
    flow = [("Read", {}), ("Edit", {}), ("Bash", {"command": "make check"})]
    cheap = [("Glob", {}), ("Grep", {}), ("Glob", {})]
    for s in ("s1", "s2"):
        rows = [identity("team-eng2")]
        for i in range(2):
            rows += [
                line(f"{s}-{i}-{j}", f"10:{i}{j}", tool, input_tokens=100)
                for j, tool in enumerate(flow)
            ]
        rows += [
            line(f"{s}-c{j}", f"11:0{j}", tool, input_tokens=1) for j, tool in enumerate(cheap)
        ]
        rows += [
            line(f"{s}-r{j}", f"11:1{j}", ("Read", {}), input_tokens=999) for j in range(5)
        ]  # one tool: no shape
        transcript(root, s, *rows)
    store = cost.open_store(tmp_path / "costs.db")
    cost.collect(store, db, root, 7, NOW)
    found = cost.repeats(store, datetime(2026, 11, 24, tzinfo=UTC))
    top = found[0]
    assert top["shape"] == ("Read", "Edit", "Bash:make check") and (
        top["count"],
        top["sessions"],
    ) == (4, 2)
    assert top["tokens"] == 1200
    assert all(
        not set(top["shape"]) <= set(r["shape"]) for r in found[1:]
    )  # not listed again, longer or shifted
    assert ("Glob", "Grep", "Glob") not in [r["shape"] for r in found]  # twice only
    table = cost.repeats_table(found, 7)
    assert "Read -> Edit -> Bash:make check | 4 | 2 |" in table


def test_the_wrap_up_just_after_a_hand_in_is_that_cards_work(tmp_path):
    board = cost.read_board(hub_db(tmp_path / "hub.db"))

    def at(clock: str) -> str:
        call = cost.Call("x", f"2026-11-30T{clock}:00.000Z", "main", "/r", {})
        return board.card("team-eng2", call)

    board.working["team-eng2"] = [("2026-11-30T11:00:00.000Z", "2026-11-30T11:10:00.000Z", OTHER)]
    assert [at("11:09"), at("11:19"), at("11:21"), at("10:59")] == [OTHER, OTHER, "", ""]


def test_every_word_of_a_shell_answer_comes_from_the_fixed_lists():
    vocabulary = {
        "other",
        *cost.PROGRAMS,
        *cost.MODULES,
        *(w for s in cost.SUBCOMMANDS.values() for w in s),
    }
    for command in (
        "TOKEN=abc hunter2 x", "export K=$(cat s) && curl u", "cd $(pwd) && git push hunter2", "uv add hunter2", "X='a b' hunter2",
    ):  # fmt: skip
        assert set(cost.shell_word(command).split()) <= vocabulary, command


def test_seeded_secrets_and_paths_never_appear_in_the_store_or_the_tables(tmp_path):
    seeded = [
        "hunter2secret",
        "clientfolder",
        "secretproject",
        "internalpkg",
        "prodhost",
        "customer-list",
    ]
    commands = (
        "TOKEN=$(echo hunter2secret ) curl x",
        "git -C clientfolder log",
        "make -C secretproject check",
        "npm -w internalpkg test",
        "docker -H prodhost ps",
        "/Users/x/clientfolder/bin/customer-list --all",
        "cat /Users/x/clientfolder/customer-list",
    )
    db, root = hub_db(tmp_path / "hub.db"), tmp_path / "projects"
    for s in ("s1", "s2"):
        rows = [identity("team-eng2")]
        for i in range(3):
            rows += [
                line(
                    f"{s}-{i}-{j}",
                    f"10:{i}{j}",
                    ("Bash", {"command": c}),
                    ("Read", {"file_path": c}),
                    branch="clientfolder",
                )
                for j, c in enumerate(commands)
            ]
        transcript(root, s, *rows)
    store = cost.open_store(tmp_path / "costs.db")
    cost.collect(store, db, root, 7, NOW)
    since = datetime(2026, 11, 24, tzinfo=UTC)
    kept = "\n".join(
        [
            *store.iterdump(),
            cost.cards_table(store, {}, since),
            cost.repeats_table(cost.repeats(store, since), 7),
        ]
    )
    assert "Bash:git log" in kept and "Bash:cat" in kept
    for word in seeded:
        assert word not in kept, word

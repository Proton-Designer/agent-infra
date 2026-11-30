"""SCRIPTS P0: what each card cost, and which tool-call shapes repeat. Measuring only, no model and no code generation.

Read from the Claude Code transcripts (~/.claude/projects) and hub.db (read-only): per API call its token counts, time, session
and the NAMES of the tools it called (a shell command as its first word or two). No message text, argument, path or output is
read into the store. The store (<data>/cost/costs.db) is derived, keeps what it has seen when a transcript is later pruned,
and re-collecting the same days changes nothing.

A call belongs to a card by: the git branch it ran on, when that branch is bound to a card; else the card its agent had in
progress at that moment (the one started last); else the card it handed in or finished within the 10 minutes before (the report
and handoff are that card's work). Anything else is "(no card)"."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

IDENTITY = re.compile(r"You are hub agent `([a-z0-9][a-z0-9._-]{0,79})`")
KINDS = ("input", "output", "cache_write", "cache_read")
USAGE = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_write": "cache_creation_input_tokens",
    "cache_read": "cache_read_input_tokens",
}
GAP_S = 600  # a longer silence between two calls is not time spent on the card
# A shell command becomes words from these lists only, so nothing a command carried (an argument, a path, a value) can be kept.
PROGRAMS = frozenset(
    "agent-job awk bash brew cat chmod claude cp curl cut date df diff docker du echo env find for gh git grep head hub hub-card"
    " if jq kill launchctl ln ls lsof make mkdir mv node npm npx ollama open osascript pgrep plutil printf ps pyright pytest"
    " python python3 rg rm ruff security sed sh shasum sleep sort source sqlite3 stat tail tar tee test tmux touch uniq unzip"
    " uv wc while xargs zip zsh".split()
)
SUBCOMMANDS = {
    name: frozenset(words.split())
    for name, words in {
        "agent-job": "test build deploy status",
        "docker": "ps run exec logs compose build pull images inspect stop start restart rm",
        "gh": "pr issue run api repo auth workflow release",
        "git": "add apply bisect blame branch cat-file check-ignore checkout cherry-pick clone commit config describe diff fetch"
        " for-each-ref grep init log ls-files ls-tree merge merge-base merge-tree mv patch-id pull push rebase reflog remote reset"
        " restore rev-list rev-parse revert rm show stash status switch symbolic-ref tag worktree",
        "hub": "agent card cost digest dispatch gate rule stats token",
        "hub-card": "bind check dispatch hook new reassign sent verdict",
        "launchctl": "bootout bootstrap kickstart list load print unload",
        "make": "build check dev format lint test",
        "npm": "build ci exec install run start test",
        "tmux": "capture-pane display display-message kill-session list-panes list-sessions new-session send-keys split-window",
        "uv": "add lock pip python remove run sync tool venv",
    }.items()
}
MODULES = frozenset("hub.cli json.tool ops pip pyright pytest ruff venv".split())
NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}")
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS calls (id TEXT PRIMARY KEY, session TEXT NOT NULL, agent TEXT NOT NULL, card TEXT NOT NULL,"
    " at TEXT NOT NULL, input INTEGER NOT NULL, output INTEGER NOT NULL, cache_write INTEGER NOT NULL,"
    " cache_read INTEGER NOT NULL, tools TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS calls_card ON calls(card)",
    "CREATE INDEX IF NOT EXISTS calls_at ON calls(at)",
)


def shell_word(command: str) -> str:
    """What kind of command it is: a known program, with a known subcommand or module where it has one, else "other". Every word
    of the answer comes from the lists above."""
    text = command.strip()
    while m := re.match(
        r"(?:cd|export)\s[^\n;&]*(?:&&|;|\n)\s*|[A-Za-z_]\w*=(?:\"[^\"]*\"|'[^']*'|\S*)[\s;]+", text
    ):
        if "=" in m.group(0) and ("$(" in m.group(0) or "`" in m.group(0)):
            return "other"  # a value made by a command: where it ends is not guessed at
        text = text[m.end() :]
    words = text.split("\n", 1)[0].split()
    first = words[0].rsplit("/", 1)[-1] if words else ""
    if first not in PROGRAMS:
        return "other"
    if (
        first.startswith("python")
        and words[1:2] == ["-m"]
        and len(words) > 2
        and words[2] in MODULES
    ):
        return f"python {words[2]}"
    known = SUBCOMMANDS.get(first, frozenset())
    sub = next((w for w in words[1:4] if w in known), "")
    return f"{first} {sub}" if sub else first


def tool_word(name: str, given: Any) -> str:
    if name == "Bash":
        return f"Bash:{shell_word(str((given or {}).get('command') or ''))}"
    return name if NAME.fullmatch(name) else "tool"


@dataclass
class Call:
    id: str
    at: str
    branch: str
    cwd: str
    tokens: dict[str, int]
    tools: list[str] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)


def read_session(paths: Iterable[Path]) -> tuple[str, list[Call]]:
    """(the hub agent of this session, its API calls in time order). One call is several lines (one per content block)."""
    who: Counter[str] = Counter()
    calls: dict[str, Call] = {}
    for path in paths:
        with path.open(errors="replace") as lines:
            for line in lines:
                said = "You are hub agent `" in line
                if not said and '"assistant"' not in line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if (
                    said
                    and e.get("type") == "attachment"
                    and "hook" in str((e.get("attachment") or {}).get("type"))
                ):
                    who.update(IDENTITY.findall(json.dumps(e["attachment"])))
                m = e.get("message")
                if (
                    e.get("type") != "assistant"
                    or not isinstance(m, dict)
                    or not isinstance(m.get("usage"), dict)
                ):
                    continue
                key = str(m.get("id") or e.get("uuid") or "")
                tokens = {k: int(m["usage"].get(v) or 0) for k, v in USAGE.items()}
                if not key or not sum(tokens.values()):
                    continue
                call = calls.get(key)
                if call is None:
                    call = calls[key] = Call(
                        key,
                        str(e.get("timestamp") or ""),
                        str(e.get("gitBranch") or ""),
                        str(e.get("cwd") or ""),
                        tokens,
                    )
                call.tokens = {k: max(call.tokens[k], tokens[k]) for k in KINDS}
                for block in m.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        if (use := str(block.get("id"))) not in call.seen:
                            call.seen.add(use)
                            call.tools.append(
                                tool_word(str(block.get("name") or ""), block.get("input"))
                            )
    named = [a for a, _ in who.most_common() if not a.startswith("cc-")]
    agent = named[0] if named else (who.most_common(1)[0][0] if who else "")
    return agent, sorted(calls.values(), key=lambda c: c.at)


@dataclass
class Board:
    """What hub.db says about cards: who had which in progress when, which branch is whose, and the titles."""

    working: dict[str, list[tuple[str, str, str]]]  # agent -> (from, to or "~", card)
    branches: list[tuple[str, str, str]]  # (repo, branch, card)
    titles: dict[str, str]

    def card(self, agent: str, call: Call) -> str:
        if call.branch not in ("", "main", "master", "HEAD"):
            for repo, branch, card in self.branches:
                if branch == call.branch and (
                    call.cwd == repo or call.cwd.startswith((f"{repo}/", f"{repo}-wt/"))
                ):
                    return card
        spans = self.working.get(agent, [])
        if live := [(start, card) for start, end, card in spans if start <= call.at < end]:
            return max(live)[1]
        at = _seconds(call.at)
        left = [
            (end, card) for _, end, card in spans if end <= call.at and at - _seconds(end) <= GAP_S
        ]
        return max(left)[1] if left else ""


def read_board(hub_db: Path) -> Board:
    db = sqlite3.connect(f"{hub_db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        cards = {
            r[0]: (r[1] or "", r[2] or "")
            for r in db.execute(
                "SELECT message_id, assignee_id, title FROM tasks WHERE team_id IS NOT NULL"
            )
        }
        states: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for task, state, at in db.execute(
            "SELECT json_extract(data,'$.task'), json_extract(data,'$.state'), created_at FROM messages"
            " WHERE kind='task_update' ORDER BY created_at, rowid"
        ):
            if task in cards:
                states[task].append((at, state or ""))
        branches = list(
            db.execute("SELECT repo, branch, task_id FROM card_branches WHERE task_id IS NOT NULL")
        )
    finally:
        db.close()
    working: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    for card, changes in states.items():
        agent, since = cards[card][0], ""
        for at, state in changes:
            if state == "working":
                since = since or at
            elif since:
                working[agent].append((since, at, card))
                since = ""
        if since:
            working[agent].append((since, "~", card))
    return Board(dict(working), branches, {c: t for c, (_, t) in cards.items()})


def sessions(root: Path, since: datetime) -> Iterator[tuple[str, list[Path]]]:
    """Every session with a transcript written to since then, its helpers' transcripts with it."""
    for main in sorted(root.glob("*/*.jsonl")):
        paths = [main, *sorted((main.parent / main.stem).glob("subagents/**/*.jsonl"))]
        if any(p.stat().st_mtime >= since.timestamp() for p in paths):
            yield main.stem, paths


def open_store(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=30)
    for statement in SCHEMA:
        db.execute(statement)
    return db


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def collect(
    store: sqlite3.Connection, hub_db: Path, root: Path, days: int = 7, now: datetime | None = None
) -> dict[str, int]:
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    board = read_board(hub_db)
    out = {"sessions": 0, "calls": 0, "on_a_card": 0}
    for session, paths in sessions(root, since):
        try:
            agent, calls = read_session(paths)
        except OSError:
            continue
        calls = [c for c in calls if c.at >= _stamp(since)]
        if not calls:
            continue
        out["sessions"] += 1
        with store:
            for c in calls:
                card = board.card(agent, c) if agent else ""
                out["calls"] += 1
                out["on_a_card"] += bool(card)
                store.execute(
                    "INSERT OR REPLACE INTO calls VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        c.id,
                        session,
                        agent,
                        card,
                        c.at,
                        *(c.tokens[k] for k in KINDS),
                        json.dumps(c.tools),
                    ),
                )
    return out


def _seconds(at: str) -> float:
    try:
        return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def card_cost(store: sqlite3.Connection, card: str) -> dict[str, Any] | None:
    rows = store.execute(
        "SELECT session, agent, at, input, output, cache_write, cache_read FROM calls WHERE card=? ORDER BY session, at",
        (card,),
    ).fetchall()
    if not rows:
        return None
    active, last = 0.0, ("", 0.0)
    for r in rows:
        at = _seconds(r[2])
        if r[0] == last[0] and 0 <= at - last[1] <= GAP_S:
            active += at - last[1]
        last = (r[0], at)
    return {
        "card": card,
        "agents": sorted({r[1] for r in rows}),
        "sessions": len({r[0] for r in rows}),
        "turns": len(rows),
        **{k: sum(r[3 + i] for r in rows) for i, k in enumerate(KINDS)},
        "active_s": int(active),
        "first": min(r[2] for r in rows),
        "last": max(r[2] for r in rows),
    }


def cards_table(store: sqlite3.Connection, titles: dict[str, str], since: datetime) -> str:
    ids = [
        r[0]
        for r in store.execute("SELECT DISTINCT card FROM calls WHERE at >= ?", (_stamp(since),))
    ]
    rows = [got for card in ids if (got := card_cost(store, card))]
    rows.sort(key=lambda r: -sum(r[k] for k in KINDS))
    lines = [
        "| card | title | turns | input | output | cache write | cache read | active min |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        title = titles.get(r["card"], "").replace("|", "/")[:60]
        lines.append(
            f"| {r['card'] or '(no card)'} | {title} | {r['turns']} | {r['input']} | {r['output']} | {r['cache_write']}"
            f" | {r['cache_read']} | {r['active_s'] // 60} |"
        )
    return "\n".join(lines)


def repeats(
    store: sqlite3.Connection, since: datetime, top: int = 20, lengths: range = range(3, 7)
) -> list[dict[str, Any]]:
    """Tool-call shapes (3 to 6 calls in a row) seen at least 3 times, in 2 or more sessions or days, ranked by the tokens of the
    turns that made those calls (so frequency x tokens). A turn's tokens are shared among the calls it made. Ranked without cache
    reads: with them the order is mostly how big the context was."""
    flows: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    for session, at, i, o, cw, cr, tools in store.execute(
        "SELECT session, at, input, output, cache_write, cache_read, tools FROM calls WHERE at >= ? ORDER BY session, at",
        (_stamp(since),),
    ):
        names = json.loads(tools)
        for name in names:
            flows[session].append(
                (name, at[:10], (i + o + cw + cr) / len(names), (i + o + cw) / len(names))
            )
    found: dict[tuple[str, ...], dict[str, Any]] = {}
    for session, flow in flows.items():
        for n in lengths:
            free: dict[tuple[str, ...], int] = {}
            for at in range(len(flow) - n + 1):
                part = flow[at : at + n]
                shape = tuple(p[0] for p in part)
                if len(set(shape)) < 2 or at < free.get(shape, 0):
                    continue  # one tool over and over is no shape; occurrences do not overlap
                free[shape] = at + n
                got = found.setdefault(
                    shape, {"n": 0, "sessions": set(), "days": set(), "tokens": 0.0, "fresh": 0.0}
                )
                got["n"] += 1
                got["sessions"].add(session)
                got["days"].add(part[0][1])
                got["tokens"] += sum(p[2] for p in part)
                got["fresh"] += sum(p[3] for p in part)
    wanted = [
        (shape, g)
        for shape, g in found.items()
        if g["n"] >= 3 and (len(g["sessions"]) > 1 or len(g["days"]) > 1)
    ]
    wanted.sort(key=lambda x: (-x[1]["fresh"], x[0]))
    chosen: list[dict[str, Any]] = []
    taken: list[tuple[str, ...]] = []
    for shape, g in wanted:
        if any(_same(shape, other) for other in taken):
            continue
        taken.append(shape)
        chosen.append(
            {"shape": shape, "count": g["n"], "sessions": len(g["sessions"]), "days": len(g["days"]),
             "tokens": int(g["tokens"]), "fresh": int(g["fresh"])}
        )  # fmt: skip
        if len(chosen) == top:
            break
    return chosen


def _same(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """One listed already: either holds the other, or they are the same run shifted by one."""
    short, long = sorted((a, b), key=len)
    inside = any(long[i : i + len(short)] == short for i in range(len(long) - len(short) + 1))
    return inside or short[1:] == long[: len(short) - 1] or short[:-1] == long[-(len(short) - 1) :]


def repeats_table(rows: list[dict[str, Any]], days: int) -> str:
    lines = [
        f"# Repeated tool-call shapes, last {days} days (tokens are per week; no code is generated from this)",
        "",
        "| # | shape | times | sessions | days | tokens/week (ranked; no cache reads) | with cache reads |",
        "|---:|---|---:|---:|---:|---:|---:|",
    ]
    for i, r in enumerate(rows, 1):
        lines.append(
            f"| {i} | {' -> '.join(r['shape'])} | {r['count']} | {r['sessions']} | {r['days']}"
            f" | {r['fresh'] * 7 // days} | {r['tokens'] * 7 // days} |"
        )
    return "\n".join(lines) + "\n"


def store_path(hub_db: Path) -> Path:
    """Beside the hub's data folder: <data>/hub/hub.db -> <data>/cost/costs.db."""
    return Path(
        os.environ.get("HUB_COST_DB") or hub_db.resolve().parent.parent / "cost" / "costs.db"
    )

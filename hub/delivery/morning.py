"""MORNING-FIVE: the daily message to Ayman, for a person who just woke up and knows no card names: a few short lines, only those
that have something to say, team names and plain words, no ids, nothing cut inside a word. No model call. The agents' digest (hub/delivery/digest) is another text."""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub.agents import wakeless
from hub.console import dod, home
from hub.console import service as svc
from hub.console.agents_router import TAILNET_MCP
from hub.console.text import oneline
from hub.console.waiting import Waiting, waiting
from hub.dashboard.router import _task_title
from hub.db.conn import Database
from hub.delivery import ladder
from hub.machines import service as machines

log = logging.getLogger("hub.digest")
LINK = TAILNET_MCP.removesuffix("/mcp") + "/dashboard"  # Home, on the tailnet only
OPEN_HOME = f"[Open Home]({LINK})"
STUCK_AFTER = timedelta(
    hours=24
)  # a card blocked on another agent for less than this may still solve itself

_URL = re.compile(r"https?://\S+")
# what a title leads with that is not words: "UI-SWEEP: ", "B5: ", "14c1c ". Without its colon a word like UTF-8 carries meaning
_CODE = re.compile(
    r"^(?:[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+:\s+|[A-Z]\d+:\s+|(?=[0-9a-f]*\d)(?=\d*[a-f])[0-9a-f]{4,}\s+)"
)
_NOT_FOR_HIM = re.compile(r"^(design|walk|review|test|hold)\b", re.I)
# names of files, branches and tools: a title that has one says nothing to a person just awake
_TECH = re.compile(
    r"`|_|\w/\w|\w\.(?:py|js|ts|md|sh|sql|css|html|json|toml|ya?ml|db)\b|\b[a-z0-9]+-[a-z0-9]+-[a-z0-9]+\b|\b(?:agent|hub)-[a-z]+\b"
    r"|\b(?:branch|worktree|commit|merge|merged|PRs?|MCP|sha|CI|hooks?|htmx|tmux|SQL|API|drills?|redteam|supervisor|node)\b",
    re.I,
)
# the definition-of-done checks Ayman would care about, by their label: (failed, not done for too long)
CHECKS = {
    "Graph rebuild drill": (
        "rebuilding the Brain's index failed its weekly test",
        "the Brain's rebuild has not been tested lately",
    ),
    "Backup restore drill": (
        "restoring a backup failed its test",
        "restoring a backup has not been tested lately",
    ),
    "Simulated reboot drill": ("the last test restart of the Mac Mini failed", ""),
    "Daily self-test": (
        "one of the hub's daily checks fails",
        "the hub's daily self-check has stopped running",
    ),
    "Stack RAM": (
        "the services use more memory on the Mac Mini than they should",
        "",
    ),  # an old reading renews itself
}


# the items of the daily self-check, as what is wrong when one fails ("" = parked work, not said)
SELF_CHECKS = {
    "redteam-due": "",
    "dod-check": "some of the hub's own requirements are not met",
    "backup-drill": "restoring a backup failed its test",
    "funnel-exposure": "the check that nothing is open to the internet failed",
    "fallback-access": "the spare way into the Mac Mini does not work",
    "stale-code": "a service is still running old code",
    "task-roundtrip": "a test task did not get through the hub",
}


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def plain(title: str) -> str:
    """A title in words, whole: no leading code or id, no address."""
    words = re.sub(r":\s+[-*•]\s+", ": ", _URL.sub("", oneline(title, 500)))  # a list's first mark
    words = _CODE.sub("", words.strip()).removesuffix(" (HIGH)").rstrip(" .:;,")
    if words[1:2].isupper():  # iOS
        return words
    return words[:1].upper() + words[1:]


def short(title: str, n: int = 70) -> str:
    """What it asks, not its explanation: up to the first colon when that stands alone; then cut after a clause, or a word."""
    words = plain(title)
    before, colon, after = words.partition(": ")
    if (
        colon
    ):  # four words say something alone; fewer need what follows, up to the end of its clause
        alone = before[:1].isalpha() and len(before.split()) >= 4
        words = before if alone else f"{before}: {re.split(r'[.;] ', after)[0]}"
    if len(words) <= n:
        return _whole(words)
    clause = max(words.rfind(mark, 0, n) for mark in (". ", "; ", ", "))
    if clause >= n * 2 // 5:
        return _whole(words[:clause])
    return _whole(words[: words.rfind(" ", 0, n)].rstrip(" ,;:-") + "…")


_CLOSES = {"(": ")", "[": "]", "{": "}", "“": "”", "«": "»", '"': '"'}


def _open_marks(words: str) -> list[tuple[int, str]]:
    """Each bracket or quotation mark that was opened and never closed: (where, what closes it)."""
    opened: list[tuple[int, str]] = []
    for i, char in enumerate(words):
        if opened and char == opened[-1][1]:
            opened.pop()
        elif char in _CLOSES and (char != '"' or _opens(words, i)):
            opened.append((i, _CLOSES[char]))
    return opened


def _opens(words: str, i: int) -> bool:
    """A straight mark opens a quotation at the start of a word; after a number or a letter it is an inch mark or an end."""
    return (i == 0 or words[i - 1] in " ([{") and words[i + 1 : i + 2].strip() != ""


def _whole(words: str) -> str:
    """Nothing ends inside a bracket or a quotation: an unfinished bracket is left out, an unfinished quotation is closed."""
    opened = _open_marks(words)
    bracket = next((i for i, close in opened if close in ")]}" and i > 0), None)
    if bracket is not None:
        words = words[:bracket].rstrip(" ,;:-…") + "…"
        opened = _open_marks(words)
    return words + "".join(close for _, close in reversed(opened))


def readable(title: str, n: int) -> str:
    """The title when he would understand it and it fits whole; else ""."""
    words = plain(title).split("; ")[0]  # two titles in one card: the first
    if (
        _NOT_FOR_HIM.match(title)
        or _NOT_FOR_HIM.match(words)
        or _TECH.search(words)
        or len(words) > n
    ):
        return ""
    return words


# a team Ayman paused or stopped is quiet on his word: nothing of it is stuck or being worked on
RESTING = "('paused','stopped','archived')"


def _raw(row: Any) -> str:
    return row["title"] or _task_title(row["body"], row["data"])


_CARDS = (
    "SELECT t.title, t.assignee_id, t.updated_at, m.body, m.data, tm.name AS team FROM tasks t"
    " JOIN messages m ON m.id=t.message_id LEFT JOIN teams tm ON tm.id=t.team_id "
)


async def finished(db: Database, start: str, end: str) -> str:
    rows = [
        r
        for r in await db.fetchall(
            _CARDS + "WHERE t.state='completed' AND t.updated_at >= ? AND t.updated_at <= ?"
            " ORDER BY t.updated_at DESC, t.message_id DESC",
            (start, end),
        )
        if not home.is_test(r["assignee_id"] or "")
    ]
    if not rows:
        return ""
    teams = Counter(r["team"] or "no team" for r in rows)
    said = f"{len(rows)} finished: " + ", ".join(f"{t} {n}" for t, n in teams.most_common()) + "."
    named = list(dict.fromkeys(x for r in rows if (x := readable(_raw(r), 60))))[:2]
    quoted = " and ".join(f"“{x}”" for x in named)
    return said + (f" Among them: {quoted}." if quoted else "")


def needs(found: Waiting, went_on: int, old_chats: int = 0) -> list[str]:
    lines = []
    if n := found.count:
        lines.append(f"Needs you: {n}" + (", first two:" if n > 2 else ""))
        lines += [f"- {short(r['title'])}" for r in found.rows[:2]]
    rest = []
    if found.to_read:
        rest.append(f"{found.to_read} message{'' if found.to_read == 1 else 's'} to read.")
    if went_on:  # a block is a note, not a lock: he still hears of it
        one = went_on == 1
        rest.append(
            f"{went_on} question{'' if one else 's'} no longer need{'s' if one else ''} you."
        )
    if (
        old_chats
    ):  # a chat app's message waits until he opens that chat: said only once it is over a day old
        one = old_chats == 1
        rest.append(
            f"{old_chats} chat{'' if one else 's'} you have not opened for over a day {'has' if one else 'have'} a message waiting."
        )
    return lines + ([" ".join(rest)] if rest else [])


def _name(agent: str, info: dict[str, Any]) -> str:
    i = info.get(agent) or {}
    team, role = i.get("team"), (i.get("role") or "").strip()
    if team and role:
        return f"{team['name']} {role[:1].lower()}{role[1:]}"
    name = i.get("display") or agent
    return name if " " in name else name.replace("-", " ")  # words, not an id


def _may_sleep(names: dict[str, str]) -> dict[str, str]:
    """Id and name of each machine whose silence is no fault."""
    return {
        h: n for h, n in {**dict(machines.KNOWN), **names}.items() if h not in machines.ALWAYS_ON
    }


async def _not_woken(db: Database) -> str:
    info = await home._agent_info(db)
    ids = [*await wakeless.agents(db), *(x["agent_id"] for x in await ladder.undeliverable(db))]
    # a machine that may sleep (any but HUB_ALWAYS_ON_MACHINES) and sleeps or is off is not something broken
    may_sleep = _may_sleep(await machines.names(db))
    away = {
        r["id"]
        for r in await db.fetchall("SELECT id, lower(machine) AS m FROM agents WHERE machine<>''")
        if any(h in r["m"] for h in may_sleep)
    }
    names = [
        _name(a, info)
        for a in dict.fromkeys(ids)
        if a not in away
        and not home.is_test(a, (info.get(a) or {}).get("revoked", False))
        and "redteam" not in a
    ]
    if not names:
        return ""
    more = f" and {len(names) - 2} more" if len(names) > 2 else ""
    return f"{', '.join(names[:2])}{more} cannot be woken"


async def _checks(db: Database, state: Any) -> tuple[list[str], list[str]]:
    """(failed, not run for too long): an overdue one is the least of what is wrong."""
    broke: list[str] = []
    late: list[str] = []
    for section in (await dod.dod_view(db, state))["sections"]:
        for row in section["rows"]:  # red-team reports are not in CHECKS: that work is parked
            failed, old = CHECKS.get(row["label"], ("", ""))
            if row["state"] == dod.BAD and failed:
                items = row["detail"].partition("failing: ")[2]
                if row["label"] == "Daily self-test" and items:  # what is wrong, by name
                    named = [
                        SELF_CHECKS.get(x, f"the daily check “{x.replace('-', ' ')}” fails")
                        for x in items.split(", ")
                    ]
                    broke += [x for x in named if x]
                else:
                    broke.append(failed)
            elif row["state"] in (dod.STALE, dod.MISSING) and old:
                late.append(old)
    return broke, late


async def stuck(
    db: Database, state: Any, owner: str, card: dict[str, Any], faults: list[str], at: datetime
) -> str:
    """The two worst of what is broken and will not mend itself."""
    bad: list[str] = [
        x["text"] for x in card["system_items"] if x["key"] != "dod"
    ]  # paused, a connector waiting
    bad += [short(re.split(r"\. ", plain(x))[0]) for x in reversed(faults)][:1]  # the newest report
    warn: list[str] = []
    late: list[str] = []
    try:
        bar = await svc.status_bar(db, state, owner)
        found = {
            p["key"] for p in await home.health_items(db, owner, bar["system"]["problems"], at)
        }
        asleep = _may_sleep(await machines.names(db)).values()
        for p in bar["system"]["problems"]:  # what he dismissed stays dismissed
            if f"health:{p['key']}" not in found:
                continue
            if p["key"] == "dod":
                broke, late = await _checks(db, state)
                bad += broke
            elif p["key"] not in ("wakeless", "undeliverable", "pipeline") and not any(
                n.lower() in p["text"].lower() for n in asleep
            ):
                (bad if p["state"] == svc.BAD else warn).append(p["text"])
        warn.insert(0, await _not_woken(db))
    except Exception:  # the message still goes, and says what it could not look at
        log.exception("morning digest: health not read")
        warn.append("the health check could not be read")
    unnamed: Counter[str] = Counter()  # cards whose titles would say nothing to him
    for r in await db.fetchall(
        _CARDS + "JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
        " WHERE b.on_kind != 'owner' AND b.created_at <= ? AND t.state NOT IN ('submitted','completed','failed','canceled')"
        f" AND COALESCE(tm.status,'') NOT IN {RESTING}"
        " GROUP BY t.message_id ORDER BY MIN(b.created_at)",
        (_iso(at - STUCK_AFTER),),
    ):
        if title := readable(_raw(r), 60):
            warn.append(
                f"“{title}” has waited over a day" + (f" ({r['team']})" if r["team"] else "")
            )
        else:
            unnamed[r["team"] or "no team"] += 1
    warn += [
        f"{n} card{'' if n == 1 else 's'} of {t} {'has' if n == 1 else 'have'} waited over a day"
        for t, n in unnamed.items()
    ]
    said = list(dict.fromkeys(x.rstrip(" .") for x in (*bad, *warn, *late) if x))
    if not said:
        return ""
    more = f"; and {len(said) - 2} more" if len(said) > 2 else ""
    return f"Stuck: {'; '.join(said[:2])}{more}."


async def working(db: Database) -> str:
    teams: dict[str, list[str]] = {}
    for r in await db.fetchall(
        _CARDS
        + f"WHERE t.state='working' AND tm.status NOT IN {RESTING} AND NOT EXISTS (SELECT 1 FROM task_blockers b"
        " WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) ORDER BY t.updated_at DESC, t.message_id DESC"
    ):
        if not home.is_test(r["assignee_id"] or ""):
            teams.setdefault(r["team"], []).append(readable(_raw(r), 45))
    said = []
    for team, titles in teams.items():
        title = next((t for t in titles if t), "")
        count = f"{len(titles)} task{'' if len(titles) == 1 else 's'}"
        said.append(f"{team}: {count}" + (f" ({title})" if title else ""))
    return f"Working now: {'; '.join(said)}." if said else ""


async def news(state: Any, at: datetime) -> list[str]:
    """One line: the top story of this morning, and where the three feeds are. Outside words: no address or mark in them does anything."""
    try:
        desk = getattr(state, "news", None)
        if desk is None or not await desk.on():
            return []
        rows = await desk.first(at.astimezone(ZoneInfo(desk.tz)).date().isoformat())
        if not rows:
            return []
        top = rows[0]
        feed = {"new": "Advancements", "talk": "Hype", "quiet": "Quiet signal"}[top.section]
        words = re.sub(r"[\[\]<>`*_]", "", _URL.sub("", oneline(top.line, 220))).strip()
        tag = ", ".join(x for x in (feed, top.source, top.claim) if x)
        return [f"AI news: {words} ({tag}). [3 feeds in News]({LINK})"]
    except Exception:  # never costs him the message
        log.exception("morning digest: news not read")
        return []


async def text(db: Database, state: Any, owner: str, went_on: int, at: datetime) -> str:
    start, end = _iso(at - timedelta(hours=24)), _iso(at)
    found = await waiting(db, state, owner, at.astimezone(UTC))
    card = found.card
    day_ago = _iso(at - timedelta(hours=24))
    old_chats = len(
        {x["agent_id"] for x in await ladder.stuck(db, at, chats=True) if x["since"] < day_ago}
    )
    lines = [
        await finished(db, start, end),
        *needs(found, went_on, old_chats),
        await stuck(db, state, owner, card, found.faults, at.astimezone(UTC)),
        await working(db),
    ]
    lines = [x for x in lines if x]
    told = await news(state, at)
    if not lines:
        quiet = "A quiet day: nothing finished, nothing waits for you, nothing is stuck."
        return "\n".join([quiet, *told, OPEN_HOME]) if told else f"{quiet} {OPEN_HOME}"
    return "\n".join([*lines, *told, OPEN_HOME])

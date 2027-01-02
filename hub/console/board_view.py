"""What the Board page shows (hub/console/board_router.py). Reads only, except `save_list` and `set_state`, which write one of
his own settings with its audit row.

Titles, subjects, questions and notes hold words from outside or from agents. They are shown to him only, on one line each, with
hidden characters made visible, and always escaped by the template."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.board import Board
from hub.collectors import config as collect
from hub.collectors import rules as mail
from hub.console import timefmt
from hub.console.text import clean, reveal
from hub.db.audit import audit
from hub.db.conn import Database
from hub.facts import card as now_card
from hub.facts import digest, words
from hub.facts import service as facts
from hub.items import plan, sender, store
from hub.owners import service as owners
from hub.rooms.errors import HubError
from hub.trust import service as trust

AHEAD = timedelta(hours=72)
MAX_ROWS = 100
LINE = 400
MAX_ENTRIES = 200


@dataclass(frozen=True)
class Part:
    key: str  # in hub_state
    name: str
    does: str
    on: str  # what "on" means for him, said before he confirms it


PARTS = {
    "trust": Part(
        trust.MODE_KEY, "Don’t trust outside text", "Text from outside, like a mail an agent passes on, never counts as your word.",
        "An agent can no longer act on outside text as if you had said it, and agents can ask you for a yes or no.",
    ),
    "facts": Part(
        facts.MODE_KEY, "Remember what you say", "What you tell one agent about yourself and your ventures, all agents know.",
        "What you say is saved, and every agent is told what is true about you now.",
    ),
    "calendar": Part(
        collect.CALENDAR_MODE_KEY, "Calendar on Home", "Your calls and flights show on Home.",
        "Your calendar is read every minute.",
    ),
    "gmail": Part(
        collect.GMAIL_MODE_KEY, "Mail on Home", "Mail that matters shows on Home: trips, and the people on your lists.",
        "New mail is looked at every 30 seconds.",
    ),
    "sender": Part(
        sender.MODE_KEY, "Alerts", "Your phone gets reminders, changes, and a summary at 8 AM and 6 PM.",
        "Your phone starts to get them.",
    ),
    "owners": Part(
        owners.MODE_KEY, "Agents take care of things", "What needs doing goes to one of your agents first, and to you when no agent does it.",
        "The agents on your lists are asked to take care of what comes in.",
    ),
}  # fmt: skip
SWITCHES = {
    "titles": Part(
        sender.TITLES_KEY, "Details in phone alerts", "An alert names the call, the mail or the place. Off: it only says what kind of thing it is.",
        "Titles and names from your mail and calendar go through the push service, which can read them.",
    ),
    "open_mail": Part(
        collect.OPEN_KEY, "Read travel mail in full", "Times and gates are taken from the text of a travel mail, not only from its subject. The text is not kept.",
        "The hub opens travel mail to find times and gates.",
    ),
}  # fmt: skip
LISTS = {
    "critical": (mail.CRITICAL_KEY, "Important senders", "Their mail is told at once. One address or domain a line, like bank.example.com."),
    "named": (mail.NAMED_KEY, "Named people", "Their mail is on Home. One address or domain a line, like pat@example.com."),
    "words": (mail.WORDS_KEY, "Critical words", "A call of yours with one of these in its title is critical. One a line, like board meeting."),
}  # fmt: skip
ACT_WORDS = {
    trust.MONEY: "Money", trust.PERMISSION: "A permission", trust.ACCOUNT: "An account", trust.IDENTITY: "Your identity",
    trust.ROUTING: "Where things go", trust.END_VENTURE: "Ending a venture",
}  # fmt: skip
MODE_WORDS = {"off": "off", "shadow": "trial", "on": "on"}
GROUPS = ("Today", "Tomorrow", "Later", "No date")
CHECKS = {
    "google": "Connect Google (read only)", "routes": "Who handles what", "critical": "Important senders",
    "named": "Named people", "words": "Critical words", "subjects": "Your ventures", "speakers": "Who may speak for you",
}  # fmt: skip
_ADDRESS = re.compile(r"(?:[^\s@<>,;\"]{1,64}@)?(?:[a-z0-9-]{1,63}\.)+[a-z0-9-]{2,63}")
_COUNTED = {
    "facts": "fact", "history": "past fact", "years": "yearly summary", "questions": "question",
    "changes": "recorded change",
}  # fmt: skip


# ---- his settings
async def set_state(
    db: Database, ctx: AuthContext, key: str, value: str, what: str, now: datetime, **detail: Any
) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,"
            " updated_by=excluded.updated_by",
            (key, value, facts.iso(now), ctx.agent_id),
        )
        await audit(c, ctx.agent_id, what, key, detail)


async def save_list(
    db: Database, ctx: AuthContext, name: str, text: str, now: datetime
) -> list[str]:
    """The whole list, or the line that is wrong and nothing saved."""
    key = LISTS[name][0]
    out = check_list(name, text)
    await set_state(db, ctx, key, json.dumps(out), "board.list", now, entries=len(out))
    return out


def check_list(name: str, text: str) -> list[str]:
    """What the list would hold, or a refusal that names the wrong line."""
    out: list[str] = []
    for line in text.splitlines():
        entry = " ".join(line.split()).lower().removeprefix("@")
        if not entry:
            continue
        if name == "words":
            if not 2 <= len(entry) <= 60:
                raise HubError(422, "a word has 2 to 60 characters")
        elif len(entry) > 254 or not _ADDRESS.fullmatch(entry):
            raise HubError(422, f"“{clean(entry, 80)}” is not a mail address or a domain")
        out.append(entry)
    out = sorted(set(out))
    if len(out) > MAX_ENTRIES:
        raise HubError(422, f"at most {MAX_ENTRIES} entries")
    return out


def parse_routes(text: str) -> list[owners.Route]:
    """One agent a line, in the order they are asked: `agent: mail, calendar`."""
    out = []
    for line in filter(None, map(str.strip, text.splitlines())):
        agent, _, can = line.partition(":")
        out.append(owners.Route(agent.strip(), frozenset(re.split(r"[\s,]+", can.strip())) - {""}))
    return out


# ---- the page
async def page(board: Board, now: datetime, query: str = "") -> dict[str, Any]:
    status = await _status(board, now)
    taps = [_tap(t) for t in await trust.open_taps(board.db, now)]
    questions = await _questions(board, now)
    items = await _items(board, now, {t["subject"].partition("|")[0] for t in taps})
    settings = await _settings(board)
    checks = _checks(status, settings)
    return {
        **status,
        "summary": _summary(status, items, len(taps) + len(questions)),
        "taps": taps,
        "questions": questions,
        "changes": await _changes(board),
        "items": items,
        "known": await _known(board, now),
        "offers": await _offers(board.db),
        "kept": await _kept(board.db, now),
        "noticed": await _noticed(board, now),
        "card": await board.db.fetchone("SELECT text, built_at FROM fact_cards"),
        "query": query,
        "found": await _found(board.db, query, now) if query else [],
        "checks": checks,
        "missing": sum(not c["done"] for c in checks),
        "words": MODE_WORDS,
        **settings,
    }


async def asked(board: Board, now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The open yes-or-no taps and fact questions: rows of Home's "Needs you" once the menu is six, and part of its number."""
    return [_tap(t) for t in await trust.open_taps(board.db, now)], await _questions(board, now)


async def needs(board: Board, now: datetime, ahead: timedelta = AHEAD) -> dict[str, Any]:
    """What Home takes over from the page: the questions, and the items of the coming days and without a date."""
    taps, questions = await asked(board, now)
    return {
        "taps": taps,
        "questions": questions,
        "items": await _items(board, now, {t["subject"].partition("|")[0] for t in taps}, ahead),
        "facts_on": await facts.mode(board.db, board.facts) == "on",
    }


def _summary(status: dict[str, Any], items: dict[str, Any], needs: int) -> dict[str, Any]:
    """The one line at the top, and why something he expects is not happening."""
    modes = {p["id"]: p["mode"] for p in status["parts"]}
    if status["all_off"]:
        state = "The board is off."
    elif status["sending"]:
        state = "The board is on."
    elif "on" in modes.values():
        state = "The board is partly on: it sends you nothing yet."
    else:
        state = "The board is on trial: it records, and tells no one."
    today = sum(len(g["rows"]) for g in items["groups"] if g["name"] == "Today")
    problems = ["You stopped alerts. Only critical news comes."] if status["stopped"] else []
    for p in status["parts"]:
        if p["id"] == "sender" and p["mode"] == "on" and not status["sending"]:
            problems.append(f"Alerts are not going out: {'; '.join(p['why'])}.")
        elif p["reads"] and p["mode"] != "off" and not p["last_ok"]:
            problems.append(f"{p['name']} is not connected: sign in to Google (see Setup).")
        elif p["reads"] and p["mode"] != "off" and p["alarm"]:
            problems.append(
                f"{p['name']} has not worked for 10 minutes: it may need a new sign-in."
            )
    return {
        "state": state,
        "today": f"{today} thing{'' if today == 1 else 's'} today.",
        "needs": f"{needs} need{'s' if needs == 1 else ''} your answer." if needs else "Nothing needs you.",
        "problems": problems,
    }  # fmt: skip


def _checks(status: dict[str, Any], settings: dict[str, Any]) -> list[dict[str, Any]]:
    """What he still has to fill in."""
    done = {
        "google": all(p["last_ok"] for p in status["parts"] if p["reads"]),
        "routes": any(r["lines"] for r in settings["routes"]),
        **{x["id"]: bool(x["entries"]) for x in settings["lists"]},
        "subjects": any(x["kind"] == "venture" for x in settings["subjects"]),
        "speakers": any(x["on"] for x in settings["speakers"]),
    }
    return [{"id": k, "name": name, "done": done[k]} for k, name in CHECKS.items()]


_SAID = {"live": "is live", "paused": "is paused", "ended": "has ended"}


def _fact(board: Board, r: Any, row: str) -> dict[str, Any]:
    """One stored fact as a sentence, with what its Change form holds."""
    name, attribute, value = r["name"], r["attribute"], r["value"]
    ends = datetime.fromisoformat(r["valid_to"]) if r["valid_to"] else None
    last = (
        (ends - timedelta(microseconds=1)).astimezone(board.tz).date().isoformat() if ends else ""
    )
    state = words.status_of(value) if attribute == "status" else None
    if state:
        value = state
        text = f"{name} {_SAID[value]}."
    elif attribute == "home" and r["subject_id"] == facts.OWNER:
        text = f"Home: {value}."
    elif attribute == "location" and r["subject_id"] == facts.OWNER:
        text = f"Away: {value}{f' until {now_card.last_day(ends, board.tz)}' if ends else ''}."
    else:
        text = f"{name} · {attribute.replace('_', ' ')}: {value}."
    return {
        "text": clean(text, LINE), "said_at": r["said_at"], "subject": name, "attribute": attribute, "value": value,
        "until": last, "row": row, "by": clean(r["said_by"], 80),
        "group": "You" if r["subject_id"] == facts.OWNER else clean(name, 80),
    }  # fmt: skip


async def _known(board: Board, now: datetime) -> list[dict[str, Any]]:
    """Every stored fact that holds now, his own first, then by what it is about."""
    rows = await board.db.fetchall(
        "SELECT f.*, s.name FROM facts f JOIN fact_subjects s ON s.id=f.subject_id WHERE f.state='current'"
        " AND (f.valid_from IS NULL OR f.valid_from <= :now) AND (f.valid_to IS NULL OR f.valid_to > :now)"
        " ORDER BY (f.subject_id != :him), s.name COLLATE NOCASE, s.id, f.attribute",
        {"now": facts.iso(now), "him": facts.OWNER},
    )
    return [_fact(board, r, f"fact-{i}") | {"doubt": bool(r["unconfirmed_since"])} for i, r in enumerate(rows)]  # fmt: skip


async def _kept(db: Database, now: datetime) -> list[dict[str, str]]:
    """Names he kept himself that hold no current fact, newest first: no row of `_known` would show them."""
    rows = await db.fetchall(
        "SELECT s.name, s.kind FROM fact_subjects s WHERE s.kind != 'self' AND s.created_by = :him AND NOT EXISTS ("
        " SELECT 1 FROM facts f WHERE f.subject_id=s.id AND f.state='current'"
        " AND (f.valid_from IS NULL OR f.valid_from <= :now) AND (f.valid_to IS NULL OR f.valid_to > :now))"
        " ORDER BY s.created_at DESC, s.id DESC LIMIT 200",
        {"now": facts.iso(now), "him": facts.OWNER},
    )
    return [{"name": clean(r["name"], 80), "kind": r["kind"]} for r in rows]


async def _offers(db: Database) -> list[dict[str, str]]:
    """Names the hub already holds that are not saved about him yet: his domains and his teams. Nothing is saved without a tap."""
    saved = {r["norm"] for r in await db.fetchall("SELECT norm FROM fact_aliases")}
    rows = await db.fetchall(
        "SELECT name, 'venture' AS kind, 0 AS o, position AS p FROM domains WHERE parent_id IS NULL"
        " UNION ALL SELECT name, 'project', 1, 0 FROM teams WHERE status != 'archived' ORDER BY o, p, name LIMIT 30"
    )
    out: list[dict[str, str]] = []
    for r in rows:
        norm = words.key(r["name"])
        if norm and norm not in saved:
            saved.add(norm)
            out.append({"name": clean(r["name"], 80), "kind": r["kind"]})
    return out


async def category_of(db: Database, subject: str, attribute: str) -> facts.Category:
    """The kind of thing a stored (or noticed) fact is, so his change or yes keeps it."""
    r = await db.fetchone(
        "SELECT f.category FROM facts f JOIN fact_aliases a ON a.subject_id=f.subject_id"
        " WHERE a.norm=? AND f.attribute=? AND f.state IN ('current','claim') ORDER BY (f.state != 'current'), f.said_at DESC",
        (words.key(subject), attribute),
    )
    return facts.Category(r["category"]) if r else facts.Category.VENTURE


async def _noticed(board: Board, now: datetime) -> list[dict[str, Any]]:
    """What an agent picked up and nobody confirmed (kept 30 days, sent to no agent): one yes makes it a fact."""
    rows = await board.db.fetchall(
        "SELECT f.*, s.name FROM facts f JOIN fact_subjects s ON s.id=f.subject_id WHERE f.state='claim'"
        " AND f.said_at > :since AND (f.valid_to IS NULL OR f.valid_to > :now) AND NOT EXISTS (SELECT 1 FROM facts h"
        "  WHERE h.state='current' AND h.subject_id=f.subject_id AND h.attribute=f.attribute"
        "  AND (h.value=f.value OR h.said_at >= f.said_at))"  # a yes never puts an older word over a newer one
        " ORDER BY f.said_at DESC LIMIT :n",
        {"since": facts.iso(now - timedelta(days=30)), "now": facts.iso(now), "n": MAX_ROWS},
    )
    return [_fact(board, r, f"noticed-{i}") for i, r in enumerate(rows)]


async def _status(board: Board, now: datetime) -> dict[str, Any]:
    db = board.db
    s = await board.sender.status(now)
    of = {
        "trust": await trust.mode(db),
        "facts": await facts.mode(db, board.facts),
        "calendar": await collect.mode(db, collect.CALENDAR_MODE_KEY, board.collect.calendar_mode),
        "gmail": await collect.mode(db, collect.GMAIL_MODE_KEY, board.collect.gmail_mode),
        "sender": s["set_to"],
        "owners": await collect.mode(db, owners.MODE_KEY, board.owners.default_mode),
    }
    why: dict[str, list[str]] = {k: [] for k in PARTS}
    sending = s["mode"] == "on"
    if of["sender"] != "off":
        why["sender"] += s["why"]
    if of["owners"] == "on" and not sending:
        why["owners"].append("Only writes down who it would ask, until alerts are on.")
    if of["owners"] != "off" and not await db.fetchone("SELECT 1 FROM item_routes"):
        why["owners"].append("No agent is on a list yet, so nobody is asked.")
    if of["facts"] == "on" and not sending:
        why["facts"].append("Its questions and news wait here: the digest needs alerts to be on.")
    if of["trust"] == "off":
        why["trust"].append("While this is off, agents cannot ask you for a yes or no.")
    rows = {r["name"]: r for r in await db.fetchall("SELECT * FROM collectors")}
    off = {
        r["collector"] for r in await db.fetchall("SELECT collector FROM sources WHERE state='off'")
    }
    for part, name in (("calendar", "calendar"), ("gmail", "mail")):
        if of[part] == "off":
            continue
        r = rows.get(name)
        if name in off:
            why[part].append("Disconnected under Sources in Settings: nothing is read.")
            continue
        if of[part] == "shadow" and sending:
            why[part].append("Rests: on trial it only runs while alerts are not on.")
        elif r is None or not r["on_since"]:
            why[part].append("Has not started yet.")
        elif r["alarm"]:
            why[part].append("Has not worked for 10 minutes. It may need a new sign-in.")
    seen = {"calendar": rows.get("calendar"), "gmail": rows.get("mail")}
    return {
        "parts": [
            {"id": k, "name": p.name, "does": p.does, "on": p.on, "mode": of[k], "why": why[k],
             "last_ok": r["last_ok"] if (r := seen.get(k)) else None, "reads": k in seen,
             "alarm": bool(r and r["alarm"])}
            for k, p in PARTS.items()
        ],
        "facts_on": of["facts"] == "on",
        "sending": sending,
        "stopped": "stopped by ayman" in s["why"],
        "queue": s["queue"],
        "all_off": all(m == "off" for m in of.values()),
    }  # fmt: skip


def _tap(t: dict[str, Any]) -> dict[str, Any]:
    """All of what he says yes to. An item's id in front of it (hub/owners) is shown as its number."""
    item, bar, target = t["subject"].partition("|")
    about = f"#{item[-6:]}: {target}" if bar and re.fullmatch(r"[0-9A-Z]{26}", item) else t["subject"]  # fmt: skip
    return {**t, "act": ACT_WORDS.get(t["act"], t["act"]), "about": clean(about, trust.MAX_SUBJECT * 4)}  # fmt: skip


async def _questions(board: Board, now: datetime) -> list[dict[str, Any]]:
    """Every open one, in the digest's own words. The digest rests a question for 14 days; here it stays."""
    rows = await board.db.fetchall(
        "SELECT q.*, s.name, f.attribute, f.value,"
        " (SELECT h.value FROM facts h WHERE h.state='current' AND h.subject_id=q.subject_id"
        "  AND h.attribute=q.statement->>'$.attribute' AND (h.valid_to IS NULL OR h.valid_to > :now)) AS holds"
        " FROM fact_questions q LEFT JOIN facts f ON f.id=q.fact_id"
        " LEFT JOIN fact_subjects s ON s.id=COALESCE(q.subject_id, f.subject_id)"
        " WHERE q.closed_at IS NULL"
        " AND (q.why != 'check' OR (f.state='current' AND (f.valid_to IS NULL OR f.valid_to > :now)))"
        " ORDER BY q.created_at LIMIT :n",
        {"now": facts.iso(now), "n": MAX_ROWS},
    )
    out = []
    for r in rows:
        kept = json.loads(r["statement"])
        text = digest._question(r, board.tz).partition(": ")[2]  # noqa: SLF001
        quote, by = kept.get("quote"), kept.get("said_by")
        # a yes settles a name only when one known name looks like it, and never an end date
        yes = r["why"] != "end_date" and (r["why"] != "name" or len(kept.get("near") or []) == 1)
        out.append(
            {"id": r["id"], "why": r["why"], "text": clean(text, LINE * 2), "quote": clean(quote, facts.MAX_QUOTE),
             "by": clean(by, 80), "yes": yes, "asked_at": r["created_at"]}
        )  # fmt: skip
    return out


async def _changes(board: Board) -> list[dict[str, Any]]:
    rows = await board.db.fetchall(
        "SELECT ch.*, s.name FROM fact_changes ch JOIN fact_subjects s ON s.id=ch.subject_id"
        " WHERE ch.undone_at IS NULL ORDER BY ch.at DESC, ch.id DESC LIMIT 10"
    )
    out = []
    for r in rows:
        text = digest._change(r, board.tz)  # noqa: SLF001
        said = text.removesuffix(f" Undo: {digest.short(r['id'])}")  # there when it can be undone
        out.append({"id": r["id"], "text": clean(said, LINE * 2), "undo": said != text, "at": r["at"]})  # fmt: skip
    return out


async def _items(
    board: Board, now: datetime, asking: set[str], ahead: timedelta = AHEAD
) -> dict[str, Any]:
    """By day, in his zone. `asking`: the items an open yes or no is about."""
    db = board.db
    live = f"state IN ({','.join('?' * len(store.LIVE))}) AND kind != 'system'"
    rows = await db.fetchall(
        f"SELECT * FROM items WHERE {live} AND (start_at IS NULL OR (start_at <= ? AND COALESCE(end_at, start_at) >= ?))"  # noqa: S608
        " ORDER BY start_at IS NULL, start_at, created_at DESC LIMIT ?",
        (*store.LIVE, store.iso(now + ahead), store.iso(now), MAX_ROWS + 1),
    )
    reminders = {
        r["item_id"]: r["at"]
        for r in await db.fetchall(
            "SELECT item_id, MIN(send_at) AS at FROM item_outbox"
            " WHERE state IN ('waiting','scheduled') AND send_at > ? GROUP BY item_id",
            (store.iso(now),),
        )
    }
    today = now.astimezone(board.tz).date()
    groups: dict[str, list[dict[str, Any]]] = {name: [] for name in GROUPS}
    for r in rows[:MAX_ROWS]:
        detail = json.loads(r["detail"])
        if r["start_at"] is None:
            group = "No date"
        else:
            days = (datetime.fromisoformat(r["start_at"]).astimezone(board.tz).date() - today).days
            group = "Today" if days <= 0 else "Tomorrow" if days == 1 else "Later"
        groups[group].append(
            {
                "id": r["id"], "number": owners.short(r["id"]), "critical": r["severity"] == "critical",
                "title": clean(r["title"], 200), "place": clean(r["place"], 120),
                "kind": plan.kind_word(r["kind"], detail).capitalize(),
                "start": r["start_at"], "all_day": bool(r["all_day"]),
                "state": _state_words(r, reminders.get(r["id"]), r["id"] in asking),
                "note": owners.UNVERIFIED if store.unverified(r["kind"], detail) else "",
            }
        )  # fmt: skip
    return {
        "groups": [{"name": name, "rows": x} for name, x in groups.items() if x],
        "shown": min(len(rows), MAX_ROWS),
        "more": len(rows) > MAX_ROWS,
    }  # fmt: skip


def _state_words(r: Any, reminder: str | None, asking: bool) -> str:
    if asking:
        return "Waiting for your answer"
    who = r["owner_id"]  # the id: a shown name can be made to look like another's
    if r["state"] == "owned" and who:
        return f"Handled by {who}"
    if r["state"] == "assigned" and who:
        return f"{who} was asked to handle it"
    if reminder:
        return f"Reminder set for {timefmt.w12(reminder)}"
    return "Seen by an agent, not checked" if r["state"] == "candidate" else "Nobody is handling it"


async def _found(db: Database, query: str, now: datetime) -> list[dict[str, Any]]:
    views = [await facts.subject_view(db, s["name"], now) for s in await facts.find(db, query, now)]
    return [{**v, "text": reveal(v["text"])} for v in views if v is not None]


async def _settings(board: Board) -> dict[str, Any]:
    db = board.db
    lists = await mail.load_lists(db)
    speaking = await trust.speakers(db)
    routes: dict[str, list[str]] = {"*": []}
    for r in await db.fetchall("SELECT * FROM item_routes ORDER BY area, position"):
        can = ", ".join(json.loads(r["can"]))
        routes.setdefault(r["area"], []).append(f"{r['agent_id']}: {can}")
    subjects = await db.fetchall(
        "SELECT s.name, s.kind, (SELECT json_group_array(a.label) FROM fact_aliases a WHERE a.subject_id=s.id"
        "  AND a.label != s.name) AS also FROM fact_subjects s WHERE s.kind != 'self' ORDER BY s.kind != 'venture', s.kind, s.name LIMIT 200"
    )
    on = {
        "titles": await board.sender.titles(),
        "open_mail": await collect.open_mail(db, board.collect),
    }
    return {
        "lists": [
            {"id": k, "title": title, "hint": hint, "entries": sorted(getattr(lists, k))}
            for k, (_, title, hint) in LISTS.items()
        ],
        "speakers": [
            {"id": i, "on": i in speaking} for i in await trust.candidates(db)
        ],
        "routes": [{"area": a, "lines": "\n".join(lines)} for a, lines in routes.items()],
        "subjects": [
            {"name": clean(s["name"], 80), "kind": s["kind"], "also": [clean(x, 80) for x in json.loads(s["also"])]}
            for s in subjects
        ],
        "switches": [
            {"id": k, "name": p.name, "does": p.does, "on": on[k]} for k, p in SWITCHES.items()
        ],
    }  # fmt: skip


# ---- before something is gone for good
async def would_forget(board: Board, ctx: AuthContext, phrase: str, now: datetime) -> list[str]:
    """What `forget` would take, from a rehearsal of the real thing. Raises what it would raise."""
    rowids: list[int] = []
    counts = await facts.forget(board.db, ctx, phrase, now, board.facts.tz, rowids)
    out = []
    known = await facts.subject_view(board.db, phrase, now) if counts["subjects"] else None
    if known:
        out.append(clean(known["text"].split("\n")[0], LINE * 2))
    for r in await board.db.fetchall(
        "SELECT s.name, f.attribute, f.value FROM facts f JOIN fact_subjects s ON s.id=f.subject_id"
        " WHERE f.rowid IN (SELECT value FROM json_each(?)) ORDER BY s.name, f.attribute",
        (json.dumps(rowids),),
    ):
        out.append(
            clean(f"{r['name']}, {r['attribute'].replace('_', ' ')}: {r['value']}", LINE * 2)
        )
    said = [f"{n} {w}{'' if n == 1 else 's'}" for k, w in _COUNTED.items() if (n := counts[k])]
    if said:
        out.append("In all: " + ", ".join(said))
    if counts["aliases"]:
        out.append(f"Other names that hold it: {counts['aliases']}")
    if counts["names_left"]:
        out.append(f"Stays, forget it by its own name: {counts['names_left']} other subject(s) with this in the name")  # fmt: skip
    return out or ["Nothing is stored under that name. It could not be brought back by an old chat."]  # fmt: skip

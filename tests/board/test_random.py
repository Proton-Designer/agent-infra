"""Random days through the whole hub: calls move and vanish, mails of every kind come, the Mini, Google and the push service go
away for a while, the hub crashes, agents are dead or do everything twice. Then: what may never be."""

from __future__ import annotations

import random
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import aiosqlite
import pytest

from hub.collectors.google import GoogleError
from hub.items.store import iso, when
from tests.board.conftest import (
    MIN,
    OWNER,
    QUIET_ID,
    WORD,
    House,
    event,
    local,
    mail,
    move,
    open_house,
    routes,
)
from tests.collectors.conftest import FRIEND, STRANGER

CHUNKS, DAYS = 20, 10  # 200 days
START, END = local(7, 55), local(22, 30)
DOWN = GoogleError("transient", "http_500")
CALLS = ("events", "event", "history", "messages", "message", "profile")


@dataclass
class Plan:
    script: list[tuple[datetime, str, Any]] = field(default_factory=list)
    calls: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # id -> critical, start, changed, off
    away: list[tuple[str, datetime, datetime]] = field(
        default_factory=list
    )  # what was gone, from, until
    gate: datetime | None = None

    def known(self, at: datetime) -> datetime:
        """When everything needed for it had worked again: a pass a minute, and up to 5 min until the push is tried again."""
        for _ in self.away:
            for _, a, b in self.away:
                if a - 2 * MIN <= at < b:
                    at = b
        return at + 7 * MIN


def some_time(rng: random.Random, first: datetime, last: datetime) -> datetime:
    n = int((last - first) / (MIN / 2))
    return first + rng.randrange(max(n, 1)) * (MIN / 2)


def make(rng: random.Random) -> Plan:
    p = Plan()
    for i in range(rng.choice((1, 2, 2, 3, 4))):
        start, critical = some_time(rng, local(9, 30), local(21, 30)), rng.random() < 0.6
        c = p.calls[f"e{i}"] = {
            "critical": critical,
            "start": start,
            "changed": START,
            "off": False,
        }
        title = f"{'Board' if critical else 'Team'} {WORD} {i}"
        more: dict[str, Any] = {"location": f"{WORD} street"} if rng.random() < 0.3 else {}
        if rng.random() < 0.4:
            more["visibility"] = "private"
        made = START if rng.random() < 0.7 else some_time(rng, START, start)
        c["changed"] = made
        p.script.append((made, "call", event(f"e{i}", start, title, **more)))
        if rng.random() < 0.45:
            at = some_time(rng, made + MIN, start) if made + 2 * MIN < start else None
            if at is None:
                continue
            c["was"], c["changed"] = start, at
            if rng.random() < 0.45:
                c["off"] = True
                p.script.append((at, "cancel", f"e{i}"))
            else:
                c["start"] = some_time(rng, at + 20 * MIN, max(at + 30 * MIN, local(22)))
                p.script.append((at, "move", (f"e{i}", c["start"])))
    for i in range(rng.randrange(3, 9)):
        kind = rng.choice(("news", "news", "person", "named", "named", "security", "travel"))
        subject = {"security": "Your verification code", "travel": "Your flight has changed"}.get(
            kind, f"{WORD} {i}"
        )
        sender = {"named": FRIEND, "travel": "Harbor Air <trips@harborair.example>"}.get(kind, STRANGER)  # fmt: skip
        extra: dict[str, Any] = {"List_Id": "<x.shop.example>"} if kind == "news" else {}
        p.script.append((some_time(rng, START + MIN, local(21)), "mail", mail(subject, sender, **extra)))  # fmt: skip
    if rng.random() < 0.4:
        first = some_time(rng, START + MIN, local(16))
        p.gate = some_time(rng, first + 10 * MIN, local(20))
        p.script.append((first, "mail", mail("Your flight AB1234 on Feb 10: gate C40, departs 11:30 PM")))  # fmt: skip
        p.script.append((p.gate, "mail", mail("Gate change: flight AB1234 on Feb 10 now leaves from gate C42")))  # fmt: skip
    for what, chance, longest in (("mini", 0.35, 180), ("google", 0.25, 90), ("push", 0.25, 60)):
        if rng.random() < chance:
            a = some_time(rng, START + 5 * MIN, local(20))
            b = a + rng.randrange(5, longest) * MIN
            p.away.append((what, a, b))
            p.script += [(a, "gone", what), (b, "back", what)]
    for what, chance in (("before", 0.3), ("after", 0.3), ("answer_lost", 0.2), ("restart", 0.3)):
        if rng.random() < chance:
            p.script.append((some_time(rng, START, local(21)), "crash", what))
    if rng.random() < 0.3:
        p.script.append((some_time(rng, local(9), local(20)), "he did it", rng.random()))
    p.script.append((some_time(rng, local(9), local(17)), "says", "Blue Kite is on hold"))
    p.script.sort(key=lambda s: s[0])
    return p


async def happen(h: House, what: str, arg: Any, rng: random.Random) -> None:
    if what == "call":
        h.events.append(arg | {"updated": iso(h.now)})
    elif what == "cancel":
        next(e for e in h.events if e["id"] == arg).update(status="cancelled", updated=iso(h.now))
    elif what == "move":
        move(next(e for e in h.events if e["id"] == arg[0]), arg[1], h.now)
    elif what == "mail":
        h.google.now = h.now
        h.google.deliver(arg)
    elif what in ("gone", "back"):
        gone = what == "gone"
        if arg == "mini":
            h.mini = not gone
        elif arg == "push":
            h.push.down = gone
        else:
            h.google.fail = dict.fromkeys(CALLS, DOWN) if gone else {}
    elif what == "crash":
        if arg == "restart":
            h.restart()
        elif arg == "answer_lost":
            h.push.answer_lost = True
        else:
            h.push.crash = arg
    elif what == "says":
        await h.say(OWNER, arg)
    elif items := [i for i in await h.items() if i["kind"] == "mail"]:
        it = items[int(arg * len(items))]
        await h.say(OWNER, f"{it['id'][-6:]} done")


async def live(h: House, p: Plan, rng: random.Random) -> None:
    """Every 30 s while something goes on, every minute while an agent works or something is away, else every 15 min."""
    busy, script = START + 2 * MIN, list(p.script)
    while h.now < END:
        while script and script[0][0] <= h.now:
            await happen(h, *script.pop(0)[1:], rng)
            busy = h.now + 3 * MIN
        await h.step()
        turn = await h.db.fetchone("SELECT 1 FROM item_turns WHERE ended_at IS NULL")
        unsure = await h.db.fetchone("SELECT 1 FROM item_outbox WHERE state='sending' OR (at_service=1 AND state='canceled')")  # fmt: skip
        if h.now < busy:
            gap = MIN / 2
        elif turn or unsure:
            gap = MIN
        elif any(a <= h.now < b + 5 * MIN for _, a, b in p.away):
            gap = 4 * MIN
        else:
            gap = 15 * MIN - (h.now - START + 10 * MIN) % (15 * MIN)
        h.now = min([h.now + gap, END, *(s[0] for s in script[:1])])
    h.push.advance(h.now)


async def check(h: House, p: Plan) -> None:
    rows = {r["push_id"]: r for r in await h.queue()}
    of = {
        r["item_id"]: r["outside_id"].rpartition("/")[2].rpartition("|")[2]
        for r in await h.db.fetchall("SELECT * FROM item_aliases WHERE source='calendar_event'")
    }
    shown = [(at, pid, text) for at, pid, text in h.push.phone if pid != QUIET_ID]
    # ---- his phone: nothing twice, nothing by the other door, nothing from outside, nothing left half done
    assert [k for k, n in Counter(pid for _, pid, _ in shown).items() if n > 1] == []
    assert h.rings == []
    assert not [text for _, _, text in h.push.phone if WORD in text]
    assert {pid for _, pid, _ in shown} <= set(rows)
    assert not [r for r in rows.values() if r["state"] in ("sending", "failed")]
    lines = Counter(
        r["subject_key"] for r in await h.db.fetchall("SELECT subject_key FROM attention_items")
    )
    assert all(n == 1 for k, n in lines.items() if k.startswith("item:"))
    # ---- agents: no outside word, nobody holds an item past its time, one act once, an item has one owner
    assert not [line for line in await h.to_agents() if WORD in line]
    for t in await h.turns():
        if t["ended_at"] is None:
            due = when(t["finish_by"] if t["accepted_at"] else t["accept_by"])
            assert due and due > h.now - 2 * MIN
    assert all(n == 1 for n in Counter(item for _, item in h.mailed).values())
    # ---- calls
    # one item each; one that was called off before the hub could see it is none
    assert all(n == 1 for n in Counter(of.values()).values())
    assert {e for e, c in p.calls.items() if not c["off"]} <= set(of.values()) <= set(p.calls)
    starts = {i["id"]: when(i["start_at"]) for i in await h.items()}
    for item_id, event_id in of.items():
        c, known = p.calls[event_id], p.known(p.calls[event_id]["changed"])
        mine = [(at, rows[pid]) for at, pid, _ in shown if rows[pid]["item_id"] == item_id]
        reminders = [at for at, r in mine if r["purpose"] == "reminder"]
        if c["off"]:
            assert not [at for at in reminders if at > known], (
                event_id,
                "a reminder of a dead call",
            )
            continue
        start = c["start"]
        assert starts[item_id] == start
        assert not [at for at in reminders if at > known and not start - 61 * MIN <= at <= start], event_id  # fmt: skip
        if c["critical"] and start < END:
            told = [at for at, _ in mine if at <= start]
            if known <= start - 60 * MIN:
                assert [at for at in reminders if start - 60 * MIN <= at < start - 15 * MIN], (event_id, "60")  # fmt: skip
            if known <= start - 15 * MIN:
                assert [at for at in reminders if start - 15 * MIN <= at <= start], (event_id, "15")
            elif known <= start:
                assert told, (event_id, "never told")
    # ---- the gate: told once
    if p.gate:
        gates = [at for at, _, text in shown if text.startswith("Gate C42")]
        repeats = [r for r in rows.values() if r["slot"] == "repeat" and r["state"] == "sent"]
        assert 1 <= len(gates) <= 1 + len(repeats), "the new gate"
        assert gates[0] <= p.known(p.gate)
    # ---- what he said is saved, and is in the digest of 18:00
    facts = await h.db.fetchall("SELECT value FROM facts WHERE state='current'")
    assert [f["value"] for f in facts] == ["paused"]
    digests = [r for r in rows.values() if r["purpose"] == "digest" and r["class"] == "now"]
    assert len(digests) <= 2
    # a Mini that comes back more than 2 h after 18:00 says what the facts part has to say at 8:00 instead
    if not any(w == "mini" and a <= local(18) and b > local(20) for w, a, b in p.away):
        assert "Blue Kite is paused" in "\n".join(await h.dm())


def at_once(m: pytest.MonkeyPatch) -> None:
    """The database answers in place instead of through its thread: the same SQL, three times as many days."""
    connect = sqlite3.connect
    m.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{**k, "check_same_thread": False}))

    async def execute(self: Any, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    m.setattr(aiosqlite.Connection, "_execute", execute)


@pytest.mark.parametrize("chunk", range(CHUNKS))
async def test_200_random_days(tmp_path, blank, chunk):
    for day in range(chunk * DAYS, (chunk + 1) * DAYS):
        rng = random.Random(day)
        folder = tmp_path / str(day)
        folder.mkdir()
        with pytest.MonkeyPatch.context() as m:
            at_once(m)
            async with open_house(folder, m, START, blank=blank) as h:
                await h.state("collect_critical_words", ["board"])
                await h.state("collect_named_people", ["bluekite.example", "harborair.example"])
                await h.call(OWNER, "POST", "/v1/facts/subjects", name="Blue Kite", kind="venture")
                await routes(h, "alpha", "bravo")
                a, b = h.agents["alpha"], h.agents["bravo"]
                a.up, b.up = rng.random() > 0.25, rng.random() > 0.2
                a.sends = b.sends = True
                a.sessions, a.dies_after_send = rng.choice((1, 1, 2)), rng.random() < 0.2
                p = make(rng)
                await h.step()
                try:
                    await live(h, p, rng)
                    await check(h, p)
                except AssertionError as e:
                    raise AssertionError(f"day {day}: {e}\n{p.away} {p.calls}") from e

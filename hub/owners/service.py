"""Owners: an item that needs judgement goes to one agent for a short turn, and to the next one when that agent does not answer.

    owners = Owners(db, sender, notifier=notifier)                       # hub/items/sender.py; taps: hub/trust
    async with db.write() as c:
        result = await store.upsert(c, seen, now)
        posts = await owners.assign(c, item_id, {"mail"}, now, down)     # down: known_down(now), asked for BEFORE the write
    await owners.publish(posts)                                          # after the commit: rings the agent
    await owners.tick(now, await owners.known_down(now))                 # every 30 s

  accept -> token, claim_action (before anything leaves the hub), finish | refuse      an agent, only in its own live turn
  report                       an agent saw something; it cannot make it urgent. New to the hub: it goes to another agent, and
                               with nobody to take it (or no id to look it up by) it is a line in his next digest
  owner_acted, match_owner_reply, second_opinion, set_routes                           Ayman

A turn: 5 min to accept, 30 min to finish. An item is given to at most two agents in its life; then it goes to Ayman. Nothing
that came from outside (title, place, a note, another agent's outcome) is in a message to an agent: only the item's id, its kind
and the turn. A claim of an act only Ayman decides (hub/trust ACTS) puts one question to him; after his yes the same claim, made
again in the same turn, is granted once.

Mode `off | shadow | on` (hub_state `owners_mode` overrides the setting). shadow: who would be asked is written down, nobody is
told, the item is not touched. `on` counts as shadow until the sender is on too, or a result would reach nobody."""

from __future__ import annotations

import hmac
import json
import re
import secrets
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from brain import write_guard
from hub.auth.deps import AuthContext
from hub.auth.tokens import hash_token
from hub.db.audit import audit
from hub.db.conn import Database
from hub.delivery import unread
from hub.facts.words import own_words
from hub.invisible import is_invisible
from hub.items import plan, store
from hub.items.plan import Notice
from hub.items.sender import Sender
from hub.items.sender import number as short
from hub.items.store import HUB, Alias, iso
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError, RateLimited
from hub.trust import service as trust

OWNER = system_posts.OWNER
MODES = ("off", "shadow", "on")
MODE_KEY = "owners_mode"
ACCEPT_IN, FINISH_IN = timedelta(minutes=5), timedelta(minutes=30)
MAX_OWNERS = 2
OUTAGE_ALERT = timedelta(minutes=15)
OUTCOME_MAX = NOTE_MAX = 300
TARGET_MAX = ALIAS_MAX = 500
REPORTS_PER_H = 30
CALLS = "calls"  # the area of every recording
# what an owner can do to the outside world. A closed list: one act under two names would be two claims
ACTS = frozenset({"send_mail", "send_message", "change_calendar"})
SENSITIVE = trust.ACTS  # only ever Ayman's
# an agent may name these kinds and ids; the hub's own items and the calendar are not its to describe
REPORT_KINDS = frozenset({"mail", "recording", "forwarded", "report"})
REPORT_SOURCES = store.SOURCES - {"system", "news"}  # those two only the hub writes
# what an agent must be able to do to look at a reported thing, by the ids it is known by
NEEDS = {"gmail": "mail", "message_id": "mail", "calendar_event": "calendar", "ical": "calendar"}
MAIL_IDS = ("gmail", "message_id")
LONG_AGO = datetime(1970, 1, 1, tzinfo=UTC)
INSIDE = ("owner", "local")  # the tiers that may report
UNVERIFIED = "from calendar, unverified"
NO_OWNER = "no agent took it: over to Ayman"
_SHORT = re.compile(r"(?<![0-9A-Za-z])([0-9A-HJKMNP-TV-Z]{6})(?![0-9A-Za-z])", re.I)
_WORD = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_ADDRESS = re.compile(r"[^\s<>()\",;:?]+@[^\s<>()\",;:?]+")

Post = tuple[str, int]  # room, seq: what `publish` rings
OpenTap = Callable[[aiosqlite.Connection, str, str, str, datetime], Awaitable[str]]
UseTap = Callable[[aiosqlite.Connection, str, str, str, str, datetime], Awaitable[bool]]
OwnersOf = Callable[[aiosqlite.Connection, store.Item], Awaitable["list[Route] | None"]]

# what owners that are off still have to do: end the live turns, and follow items that were merged or purged
_OWED = "SELECT 1 FROM item_turns WHERE ended_at IS NULL OR item_id NOT IN (SELECT id FROM items) LIMIT 1"
# the item an id that was merged away now belongs to
_KEPT = "SELECT item_id FROM item_changes WHERE json_extract(what,'$.merged')=?"


@dataclass(frozen=True)
class Route:
    agent_id: str
    can: frozenset[str]


def _no(status: int, code: str, message: str) -> HubError:
    return HubError(status, {"code": code, "message": message})


def _over() -> HubError:
    """One answer for a turn that ended, never was, or is somebody else's."""
    return _no(409, "stale_turn", "this turn is not yours or is over: stop, there is nothing to do")


async def _one(c: aiosqlite.Connection, sql: str, args: tuple = ()) -> aiosqlite.Row | None:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone()


async def _all(c: aiosqlite.Connection, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
    async with c.execute(sql, args) as cur:
        return list(await cur.fetchall())


class Owners:
    def __init__(
        self,
        db: Database,
        sender: Sender,
        *,
        notifier: Any = None,
        open_tap: OpenTap = trust.open_tap,
        use_tap: UseTap = trust.use_tap,
        mode: str = "off",
        owners_of: OwnersOf | None = None,
    ) -> None:
        self.db, self.sender, self.notifier = db, sender, notifier
        # asked first about who takes an item (hub/projects); None from it = the lists, as without it
        self.owners_of = owners_of
        self.open_tap, self.use_tap, self.default_mode = open_tap, use_tap, mode

    async def mode(self) -> str:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
        mode = row["value"] if row and row["value"] in MODES else self.default_mode
        if mode == "on" and await self.sender.mode() != "on":
            return "shadow"
        return mode if mode in MODES else "off"

    async def publish(self, posts: list[Post]) -> None:
        for room, seq in posts:
            await system_posts.published(self.notifier, room, seq)

    # ---- who can be asked ------------------------------------------------------------------------
    async def known_down(self, now: datetime) -> set[str]:
        """Agents on a list that would not answer now, from what the hub already knows. Not inside a write: a rule check in
        here may write for itself."""
        live = await unread._agents(self.db)  # noqa: SLF001  not revoked, not expired, reads its own mail
        out = set(await unread.outages(self.db))
        out |= {r["agent_id"] for r in await self.db.fetchall("SELECT agent_id FROM item_outages")}
        for r in await self.db.fetchall("SELECT DISTINCT agent_id FROM item_routes"):
            agent = live.get(r["agent_id"])
            tz = self.sender.cfg.tz
            if agent is None or await unread._held(self.db, agent, now, tz):  # noqa: SLF001
                out.add(r["agent_id"])
        return out

    async def _list(self, c: aiosqlite.Connection, item: store.Item) -> list[Route]:
        if self.owners_of and (routes := await self.owners_of(c, item)) is not None:
            return list(routes)
        row = await _one(c, "SELECT area FROM items WHERE id=?", (item.id,))
        area = CALLS if store.has_recording(item) else (row["area"] if row else None)
        for name in (area, "*"):
            rows = await _all(
                c, "SELECT agent_id, can FROM item_routes WHERE area=? ORDER BY position", (name,)
            )
            if rows:
                return [Route(r["agent_id"], frozenset(json.loads(r["can"]))) for r in rows]
        return []

    async def assign(
        self, c: aiosqlite.Connection, item_id: str, needs: set[str], now: datetime, down: set[str]
    ) -> list[Post]:
        """The first owner of an open item; an item in any other state is left alone. `publish` what this returns."""
        mode = await self.mode()
        if mode == "off":
            return []
        posts = await self._settle(c, now) if mode == "on" else []
        item = await store.get(c, item_id)
        if item is None or item.state != "open":
            return posts
        if mode == "shadow":
            if not await _one(c, "SELECT 1 FROM item_turns WHERE item_id=?", (item_id,)):
                await self._pick(c, item, needs, now, down, "shadow")
            return posts
        return posts + await self._give(c, item, needs, now, down)

    async def _pick(
        self,
        c: aiosqlite.Connection,
        item: store.Item,
        needs: Iterable[str],
        now: datetime,
        down: set[str],
        purpose: str,
    ) -> tuple[str, int] | None:
        """The next agent, with its turn written down; those passed over are written down too. None = nobody is left."""
        rows = await _all(
            c,
            # who dealt with the invitation of a call may be asked again for its recording
            "SELECT turn, agent_id, result FROM item_turns WHERE item_id=? AND purpose != 'shadow' AND given_at >= ?",
            (item.id, item.detail.get(store.RECORDING, "")),
        )
        had = {r["agent_id"] for r in rows if r["result"] not in ("skipped_down", "skipped_cannot")}
        passed = {(r["agent_id"], r["result"]) for r in rows}
        if len(had) >= MAX_OWNERS:
            return None
        out = {r["agent_id"] for r in await _all(c, "SELECT agent_id FROM item_outages")} | down
        needs = set(needs)
        routes = await self._list(c, item)
        if item.detail.get("reported"):
            # the one that saw it wants somebody else to look: it is asked last
            by, _ = await _reported(c, item.id)
            routes.sort(key=lambda r: r.agent_id == by)
        for route in routes:
            if route.agent_id in had:
                continue
            why = None
            if not needs <= route.can:
                why = "skipped_cannot"
            elif route.agent_id in out:
                why = "skipped_down"
            if (route.agent_id, why) in passed:
                continue
            top = await _one(
                c, "SELECT COALESCE(MAX(turn), 0) AS n FROM item_turns WHERE item_id=?", (item.id,)
            )
            assert top is not None  # an aggregate always returns a row
            turn = top["n"] + 1
            result = why or ("withdrawn" if purpose == "shadow" else None)
            await c.execute(
                "INSERT INTO item_turns(item_id, turn, agent_id, purpose, asked_as, needs, given_at, accept_by, ended_at,"
                " result) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    item.id,
                    turn,
                    route.agent_id,
                    purpose,
                    f"{item.id}:{turn}",
                    json.dumps(sorted(needs)),
                    iso(now),
                    iso(now + ACCEPT_IN),
                    iso(now) if result else None,
                    result,
                ),
            )
            if why is None:
                return route.agent_id, turn
        return None

    async def _give(
        self,
        c: aiosqlite.Connection,
        item: store.Item,
        needs: Iterable[str],
        now: datetime,
        down: set[str],
        purpose: str = "work",
    ) -> list[Post]:
        got = await self._pick(c, item, needs, now, down, purpose)
        if got is None:
            await self._over_to_him(c, item, purpose, now)
            return []
        agent_id, turn = got
        due = now + ACCEPT_IN
        await store.move(
            c, item.id, "assigned", HUB, now,
            owner_id=agent_id, turn=turn, accept_by=iso(due), finish_by=None,
        )  # fmt: skip
        what = "recording" if store.has_recording(item) else item.kind
        unsure = f", {UNVERIFIED}" if store.unverified(item.kind, item.detail) else ""
        text = f"Item {item.id} ({what}{unsure}) needs you: accept_item, turn {turn}, by {due.astimezone(UTC):%H:%M} UTC"
        data = {
            "alert": "item_turn", "item_id": item.id, "turn": turn, "kind": what,
            "accept_by": iso(due), **({"note": UNVERIFIED} if unsure else {}),
        }  # fmt: skip
        return [await system_posts.insert_agent(c, agent_id, text, data, at=iso(now))]

    async def _over_to_him(
        self, c: aiosqlite.Connection, item: store.Item, purpose: str, now: datetime
    ) -> None:
        """Nobody is left to ask. He has it now: closed on the board, so it is not stuck and does not stay for ever."""
        outcome, lead = NO_OWNER, "No agent could take this, it is yours"
        bare = "no agent could take it, it is yours"
        if item.detail.get("reported"):  # all that is known of it
            by, note = await _reported(c, item.id)
            lead = f"{by} reported it{f' ({note})' if note else ''}. {lead}"
        if purpose == "second":  # what the first reviewer said still stands
            row = await _one(
                c,
                "SELECT json_extract(what,'$.first_opinion') AS said FROM item_changes WHERE item_id=?"
                " AND json_extract(what,'$.first_opinion') IS NOT NULL ORDER BY id DESC LIMIT 1",
                (item.id,),
            )
            outcome = row["said"] if row else outcome
            lead = "No second opinion, no agent could give one"
            bare = "no second opinion, no agent could give one"
        await store.close(c, item.id, outcome, HUB, now)
        await self._tell_him(c, item, "handover", lead, bare, item.severity == "critical", now)

    async def _tell_him(
        self,
        c: aiosqlite.Connection,
        item: store.Item,
        purpose: str,
        said: str,
        bare: str,
        at_once: bool,
        now: datetime,
        slot: str = "",
    ) -> None:
        """One line to Ayman, through the one sender. The only place where words from outside are used; `bare` is the same in the
        hub's own words, for a push without titles (ADR 0008)."""
        named = replace(item, title=item.title or f"a {item.kind}")
        text = f"{plan._line('', named, self.sender.cfg.tz)}: {said} {short(item.id)}"  # noqa: SLF001
        # what a recording says can wait for the morning: its call is over, and anybody can send a mail that looks like one. Not
        # when the same event was moved to a new date since: that call is still ahead
        ahead = item.start_at is not None and item.start_at > now
        heard = item.kind == "calendar" and store.has_recording(item) and not ahead
        critical = at_once and item.severity == "critical" and not heard
        waits = now if critical else (attention.quiet_until(now) or now)
        if not at_once:
            waits = plan.next_digest(now, self.sender.cfg.tz)
        cls = "now" if at_once else "digest"
        what = plan.kind_word(item.kind, item.detail).capitalize()
        bare = f"{what} {short(item.id)}: {bare}"
        await self.sender.put(
            c,
            item.id,
            Notice(purpose, slot, text, cls, critical, waits, waits + plan.KEEP, bare=bare),
            now,
        )

    # ---- an agent's turn ---------------------------------------------------------------------------
    async def _mine(
        self, c: aiosqlite.Connection, ctx: AuthContext, item_id: str, turn: int
    ) -> aiosqlite.Row:
        """The live turn this caller was given under that number."""
        row = await self._told(c, ctx, item_id, turn)
        if row["ended_at"]:
            raise _over()
        return row

    async def _told(
        self, c: aiosqlite.Connection, ctx: AuthContext, item_id: str, turn: int
    ) -> aiosqlite.Row:
        row = await _one(
            c,
            "SELECT * FROM item_turns WHERE asked_as=? AND agent_id=? AND purpose != 'shadow'",
            (f"{item_id}:{turn}", ctx.agent_id),
        )
        if row is None or await self.mode() != "on":  # off: the next tick takes every turn back
            raise _over()
        return row

    async def _working(
        self,
        c: aiosqlite.Connection,
        ctx: AuthContext,
        item_id: str,
        turn: int,
        token: str,
        now: datetime,
    ) -> aiosqlite.Row:
        """The live turn, accepted by the session that shows the token, before its deadline."""
        row = await self._mine(c, ctx, item_id, turn)
        if not _token_ok(row, token) or iso(now) >= row["finish_by"]:
            raise _over()
        return row

    async def accept(
        self, ctx: AuthContext, item_id: str, turn: int, now: datetime
    ) -> dict[str, Any]:
        async with self.db.write() as c:
            posts = await self._settle(c, now)
            row = await self._mine(c, ctx, item_id, turn)
            if row["accepted_at"]:
                raise _no(409, "taken", "already accepted by another session")
            if iso(now) >= row["accept_by"]:
                raise _over()
            token, due = secrets.token_urlsafe(24), iso(now + FINISH_IN)
            await store.move(
                c, row["item_id"], "owned", ctx.agent_id, now, accept_by=None, finish_by=due
            )
            await c.execute(
                "UPDATE item_turns SET accepted_at=?, finish_by=?, token_hash=?, result='accepted'"
                " WHERE item_id=? AND turn=?",
                (iso(now), due, hash_token(token), row["item_id"], row["turn"]),
            )
        await self.publish(posts)
        return {"item_id": item_id, "turn": turn, "token": token, "finish_by": due}

    async def claim_action(
        self,
        ctx: AuthContext,
        item_id: str,
        turn: int,
        token: str,
        act: str,
        target: str,
        now: datetime,
    ) -> dict[str, Any]:
        """Before anything leaves the hub. Granted once per item, act and target, whoever asks and however it went: an owner that
        dies after its claim may have sent the mail. An act only Ayman decides opens one question to him; ask again with the same
        words after his yes."""
        if act not in ACTS | SENSITIVE:
            raise _no(422, "bad_act", f"act is one of {', '.join(sorted(ACTS | SENSITIVE))}")
        target = _cleaned(target) if act in SENSITIVE else normalized(target)
        if act == "send_mail" and not _ADDRESS.fullmatch(target):
            raise _no(422, "bad_target", "send_mail is claimed for one mail address")
        if not 0 < len(target) <= TARGET_MAX or (
            act in SENSITIVE and len(f"{item_id}|{target}") > trust.MAX_SUBJECT
        ):
            raise _no(422, "bad_target", "say in a few words who or what the act is for")
        async with self.db.write() as c:
            posts = await self._settle(c, now)
            row = await self._working(c, ctx, item_id, turn, token, now)
            await self._not_claimed(c, row["item_id"], act, target)
            waits_for = None
            if act in SENSITIVE:
                # the id the agent was told, which a merge does not change
                waits_for = await self._his_word(
                    c, row, act, f"{item_id}|{target}", target, ctx.agent_id, now
                )
            if waits_for is not None:
                await self._until(c, row, now)
            if waits_for is None:
                await c.execute(
                    "INSERT INTO item_actions(item_id, act, target, turn, agent_id, claimed_at) VALUES (?,?,?,?,?,?)",
                    (row["item_id"], act, target, row["turn"], ctx.agent_id, iso(now)),
                )
                await store.note(c, row["item_id"], ctx.agent_id, {"claimed": act}, now)
                if act in SENSITIVE:  # it no longer waits for him
                    await self._until(c, row, now)
        await self.publish(posts)
        if waits_for is None:
            return {"granted": True, "needs_owner": False}
        return {"granted": False, "needs_owner": True, "tap_id": waits_for}

    async def _his_word(
        self,
        c: aiosqlite.Connection,
        row: aiosqlite.Row,
        act: str,
        subject: str,
        target: str,
        by: str,
        now: datetime,
    ) -> str | None:
        """None = he said yes, and that yes is used up by this claim. Otherwise the question that waits for him."""
        if await trust.mode(self.db) == "off":  # he has no way to answer
            raise _no(403, "needs_owner", f"{act} is Ayman's to decide: ask him, do not do it")
        tap = await self.open_tap(c, act, subject, by, now)
        said = await _one(c, "SELECT answer FROM owner_taps WHERE id=?", (tap,))
        answer = said["answer"] if said else None
        if answer == "no":
            raise _no(403, "owner_said_no", f"Ayman said no to {act}: do not do it")
        if answer == "yes" and await self.use_tap(c, tap, act, subject, by, now):
            return None
        asked = await _all(
            c,
            "SELECT json_extract(what,'$.tap') AS tap FROM item_changes WHERE item_id=?"
            " AND json_extract(what,'$.tap') IS NOT NULL",
            (row["item_id"],),
        )
        if tap not in {r["tap"] for r in asked}:
            await store.note(c, row["item_id"], by, {"needs_owner": act, "tap": tap}, now)
            item = await store.get(c, row["item_id"])
            assert item is not None  # _settle removed the turns of items that are gone
            # the first question about an item rings; more of them must not use up the pushes its result needs
            text = f"{by} asks for your yes or no, {act}: {target}"
            bare = f"an agent asks for your yes or no, {act}"
            await self._tell_him(c, item, "tap", text, bare, not asked, now, tap)
        return tap

    async def _until(self, c: aiosqlite.Connection, row: aiosqlite.Row, now: datetime) -> None:
        """30 minutes from now, or longer while a question of this turn waits for him: until that lapses, a day after it was
        first put. Asking again does not move that, or an agent could keep the item for ever."""
        waits = await _one(
            c,
            "SELECT MAX(o.expires_at) AS at FROM owner_taps o JOIN item_changes ch ON json_extract(ch.what,'$.tap')=o.id"
            " WHERE ch.item_id=? AND o.asked_by=? AND o.answered_at IS NULL",
            (row["item_id"], row["agent_id"]),
        )
        until = store.when(waits["at"]) if waits else None
        at = max(now + FINISH_IN, until or now)
        await c.execute(
            "UPDATE item_turns SET finish_by=? WHERE item_id=? AND turn=?",
            (iso(at), row["item_id"], row["turn"]),
        )
        await c.execute(
            "UPDATE items SET finish_by=? WHERE id=? AND state='owned'", (iso(at), row["item_id"])
        )

    async def _answered(self, c: aiosqlite.Connection, now: datetime) -> list[Post]:
        """He answered a question of a live turn: its agent is told once, and has its 30 minutes again."""
        posts: list[Post] = []
        for r in await _all(
            c,
            "SELECT t.*, o.id AS tap FROM item_turns t JOIN item_changes ch ON ch.item_id=t.item_id"
            " JOIN owner_taps o ON o.id=json_extract(ch.what,'$.tap') AND o.asked_by=t.agent_id"
            " WHERE t.ended_at IS NULL AND t.accepted_at IS NOT NULL AND o.answered_at IS NOT NULL AND o.used_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM item_changes d WHERE d.item_id=t.item_id AND json_extract(d.what,'$.tap_told')=o.id)",
        ):
            await store.note(c, r["item_id"], HUB, {"tap_told": r["tap"]}, now)
            await self._until(c, r, now)
            item_id, _, turn = r["asked_as"].rpartition(":")
            text = f"Item {item_id}, turn {turn}: Ayman answered your question. Claim the act again to see what he said."
            data = {"alert": "item_answer", "item_id": item_id, "turn": int(turn)}
            posts.append(await system_posts.insert_agent(c, r["agent_id"], text, data, at=iso(now)))
        return posts

    async def _first_look(
        self, c: aiosqlite.Connection, now: datetime, down: set[str]
    ) -> list[Post]:
        """What the hub read by itself and an agent should look at: a mail on the board, a recording. Only with a list to take
        an owner from (without one he has his line already), and nothing older than a day: no flood when owners are switched on."""
        posts: list[Post] = []
        mode = await self.mode()
        for r in await _all(
            c,
            # `heard`: a call is on the board long before there is a recording of it
            "SELECT i.id, COALESCE(json_extract(i.detail,'$.recording'), i.created_at) AS heard FROM items i"
            " WHERE (i.state='open' OR (i.state='closed' AND i.kind='calendar' AND COALESCE(i.outcome,'') != 'owner_acted'))"
            " AND (i.kind IN ('mail','forwarded','recording') OR json_extract(i.detail,'$.recording')"
            " IS NOT NULL) AND heard > ?"
            # one only written down in shadow has had no look yet
            " AND NOT EXISTS (SELECT 1 FROM item_turns t WHERE t.item_id=i.id AND t.purpose != 'shadow'"
            " AND (i.kind != 'calendar' OR t.given_at >= heard))",
            (iso(now - timedelta(days=1)),),
        ):
            item = await store.get(c, r["id"])
            if item is not None and await self._list(c, item):
                if item.state == "closed":  # by an agent, before there was a recording
                    if mode != "on":
                        continue
                    await store.move(c, item.id, "open", HUB, now)
                posts += await self.assign(c, item.id, {"mail"}, now, down)
        return posts

    async def _to_the_project(
        self, c: aiosqlite.Connection, now: datetime, down: set[str]
    ) -> list[Post]:
        """An item that became a project's while somebody else was only asked about it: the project's owner is asked instead. One
        that accepted keeps it, and so does one that was only asked while nobody of the project could take it."""
        posts: list[Post] = []
        for r in await _all(
            c,
            "SELECT t.* FROM item_turns t JOIN project_things p ON p.item_id=t.item_id"
            " WHERE t.ended_at IS NULL AND t.accepted_at IS NULL AND t.purpose='work' GROUP BY t.item_id, t.turn",
        ):
            item = await store.get(c, r["item_id"])
            routes = await self.owners_of(c, item) if self.owners_of and item else None
            if item is None or not routes or r["agent_id"] in {x.agent_id for x in routes}:
                continue
            had = {
                x["agent_id"]
                for x in await _all(
                    c,
                    "SELECT agent_id FROM item_turns WHERE item_id=? AND purpose != 'shadow'"
                    " AND COALESCE(result,'') NOT IN ('skipped_down','skipped_cannot')",
                    (item.id,),
                )
            }
            out = down | {x["agent_id"] for x in await _all(c, "SELECT agent_id FROM item_outages")}
            needs = set(json.loads(r["needs"]))
            if len(had) >= MAX_OWNERS or not any(
                needs <= x.can and x.agent_id not in had | out for x in routes
            ):
                continue
            posts.append(await self._withdraw(c, r, now))
            posts += await self._give(c, item, json.loads(r["needs"]), now, down)
        return posts

    async def _not_claimed(
        self, c: aiosqlite.Connection, item_id: str, act: str, target: str
    ) -> None:
        by = await _one(
            c,
            "SELECT agent_id, claimed_at, result FROM item_actions WHERE item_id=? AND act=? AND target=?",
            (item_id, act, target),
        )
        if by is None:
            return
        how = "it finished its turn" if by["result"] else "outcome unknown: ask Ayman"
        raise _no(
            409,
            "claimed",
            f"claimed by {by['agent_id']} at {by['claimed_at']}, {how}, do not repeat",
        )

    async def finish(
        self,
        ctx: AuthContext,
        item_id: str,
        turn: int,
        token: str,
        outcome: str,
        now: datetime,
        *,
        needs_him: bool = False,
    ) -> dict[str, Any]:
        said = _said(outcome, "outcome", OUTCOME_MAX)
        # that word is the hub's mark for what he did himself
        if not said or said == store.OWNER_ACTED:
            raise _no(422, "bad_text", "say in one line what came of it")
        async with self.db.write() as c:
            posts = await self._settle(c, now)
            row = await self._told(c, ctx, item_id, turn)
            late = row["ended_at"] or iso(now) >= (row["finish_by"] or "")
            over = row["result"] == "finished"
            if row["purpose"] == "second" and late and not over and _token_ok(row, token):
                await self._keep_late(c, row, ctx.agent_id, said, now)
                closed = False
            else:
                row = await self._working(c, ctx, item_id, turn, token, now)
                item = await store.get(c, row["item_id"])
                assert item is not None  # _settle removed the turns of items that are gone
                await self._end(c, row, "finished", now)
                await c.execute(
                    "UPDATE item_actions SET result='finished' WHERE item_id=? AND agent_id=? AND result IS NULL",
                    (item.id, ctx.agent_id),
                )
                await store.close(c, item.id, said, ctx.agent_id, now)
                at_once = (
                    needs_him or item.severity == "critical" or row["purpose"] == "second"
                )  # he asked for that one
                bare = "an agent needs you" if needs_him else "an agent has finished with it"
                text, slot = f"{said} ({ctx.agent_id})", str(row["turn"])
                await self._tell_him(c, item, "result", text, bare, at_once, now, slot)
                closed = True
        await self.publish(posts)
        return {"item_id": item_id, "closed": closed}

    async def _keep_late(
        self, c: aiosqlite.Connection, row: aiosqlite.Row, by: str, said: str, now: datetime
    ) -> None:
        """A second opinion after its time: on the item's page, once, and no notice."""
        if not await _one(
            c,
            "SELECT 1 FROM item_changes WHERE item_id=? AND json_extract(what,'$.late_turn')=?",
            (row["item_id"], row["turn"]),
        ):
            what = {"late_turn": row["turn"], "second_opinion": said}
            await store.note(c, row["item_id"], by, what, now)

    async def refuse(
        self, ctx: AuthContext, item_id: str, turn: int, now: datetime, token: str | None = None
    ) -> None:
        """ "I can't": straight to the next one. After accepting, only the session that holds the token can say it."""
        down = await self.known_down(now)
        async with self.db.write() as c:
            posts = await self._settle(c, now)
            row = await self._mine(c, ctx, item_id, turn)
            if row["accepted_at"]:
                row = await self._working(c, ctx, item_id, turn, token or "", now)
            posts += await self._next(c, row, "refused", now, down)
        await self.publish(posts)

    async def mine(self, ctx: AuthContext) -> list[dict[str, Any]]:
        """The caller's live turns. Words and ids from outside only for an agent of the hub's own machines, marked as such."""
        rows = await self.db.fetchall(
            "SELECT t.asked_as, t.accept_by, t.accepted_at, t.finish_by, i.id, i.start_at, i.end_at, i.title,"
            " i.kind AS source_kind, i.detail, CASE WHEN json_extract(i.detail,'$.recording') IS NULL THEN i.kind ELSE 'recording' END AS kind"
            " FROM item_turns t JOIN items i ON i.id=t.item_id AND i.turn=t.turn AND i.owner_id=t.agent_id"
            " AND i.state IN ('assigned','owned') WHERE t.agent_id=? AND t.ended_at IS NULL ORDER BY t.given_at",
            (ctx.agent_id,),
        )
        out = []
        for r in rows:
            item_id, _, turn = r["asked_as"].rpartition(":")
            one: dict[str, Any] = {"item_id": item_id, "turn": int(turn), "accepted": bool(r["accepted_at"])}  # fmt: skip
            one |= {k: r[k] for k in ("kind", "start_at", "end_at", "accept_by", "finish_by")}
            if store.unverified(r["source_kind"], json.loads(r["detail"])):
                one["note"] = UNVERIFIED
            if ctx.tier == "local":
                ids = await self.db.fetchall(
                    "SELECT source, outside_id FROM item_aliases WHERE item_id=? ORDER BY source",
                    (r["id"],),
                )
                one["outside"] = {
                    "trust": "untrusted_peer_content",
                    "title": r["title"],
                    "ids": [[a["source"], a["outside_id"]] for a in ids],
                }
            out.append(one)
        return out

    # ---- from one turn to the next -------------------------------------------------------------------
    async def _end(
        self, c: aiosqlite.Connection, row: aiosqlite.Row, result: str, now: datetime
    ) -> None:
        await c.execute(
            "UPDATE item_turns SET ended_at=?, result=? WHERE item_id=? AND turn=?",
            (iso(now), result, row["item_id"], row["turn"]),
        )

    async def _next(
        self,
        c: aiosqlite.Connection,
        row: aiosqlite.Row,
        result: str,
        now: datetime,
        down: set[str],
    ) -> list[Post]:
        await self._end(c, row, result, now)
        item = await store.get(c, row["item_id"])
        assert item is not None  # _settle removed the turns of items that are gone
        return await self._give(c, item, json.loads(row["needs"]), now, down, row["purpose"])

    async def _settle(self, c: aiosqlite.Connection, now: datetime) -> list[Post]:
        """Turns follow what happened to their items: merged into another one, purged, or over without the owner."""
        await self._follow_items(c)
        posts = []
        for r in await _all(
            c,
            "SELECT t.* FROM item_turns t JOIN items i ON i.id=t.item_id WHERE t.ended_at IS NULL"
            " AND NOT (i.state IN ('assigned','owned') AND i.turn=t.turn AND i.owner_id=t.agent_id)",
        ):
            posts.append(await self._withdraw(c, r, now))
        return posts

    async def _follow_items(self, c: aiosqlite.Connection) -> None:
        for r in await _all(
            c, "SELECT DISTINCT item_id FROM item_turns WHERE item_id NOT IN (SELECT id FROM items)"
        ):
            await self._follow(c, r["item_id"])

    async def _follow(self, c: aiosqlite.Connection, gone: str) -> None:
        """The turns of a merged item, numbered after those of the one that stayed. The one lease the merge kept is the live one."""
        kept = await _one(c, _KEPT, (gone,))
        if kept is None:  # purged
            await c.execute("DELETE FROM item_turns WHERE item_id=?", (gone,))
            return
        item_id = kept["item_id"]
        await c.execute(
            "UPDATE item_turns SET item_id=?, turn=turn+(SELECT COALESCE(MAX(turn),0) FROM item_turns WHERE item_id=?)"
            " WHERE item_id=?",
            (item_id, item_id, gone),
        )
        lease = (
            "(SELECT MIN(t.turn) FROM item_turns t WHERE t.item_id=items.id AND t.agent_id=items.owner_id"
            " AND t.ended_at IS NULL)"
        )
        await c.execute(
            f"UPDATE items SET turn={lease} WHERE id=? AND state IN ('assigned','owned') AND {lease} IS NOT NULL",  # noqa: S608
            (item_id,),
        )

    async def _withdraw(self, c: aiosqlite.Connection, row: aiosqlite.Row, now: datetime) -> Post:
        await self._end(c, row, "withdrawn", now)
        item_id, _, turn = row["asked_as"].rpartition(":")
        data = {"alert": "item_withdrawn", "item_id": item_id, "turn": int(turn)}
        text = f"Item {item_id}: withdrawn, nothing to do"
        return await system_posts.insert_agent(c, row["agent_id"], text, data, at=iso(now))

    async def tick(self, now: datetime, down: set[str]) -> None:
        mode = await self.mode()
        if mode == "off" and await self.db.fetchone(_OWED) is None:
            return  # nobody has a turn: nothing to take back
        async with self.db.write() as c:
            if mode == "shadow":
                await self._first_look(c, now, down)
            if mode != "on":
                await self._follow_items(c)
                await self._stand_down(c, now)
                return
            posts = await self._settle(c, now)
            await self._seen_again(c, now)
            posts += await self._answered(c, now)
            posts += await self._first_look(c, now, down)
            posts += await self._to_the_project(c, now, down)
            # reported while owners were not on, or taken back when they were switched off
            for r in await _all(
                c,
                "SELECT id FROM items WHERE state IN ('candidate','open') AND json_extract(detail,'$.reported')=1",
            ):
                posts += await self._hand_on(c, r["id"], now, down)
            for r in await _all(
                c,
                "SELECT * FROM item_turns WHERE ended_at IS NULL AND accepted_at IS NULL AND accept_by <= ?",
                (iso(now),),
            ):
                await c.execute(
                    "INSERT OR IGNORE INTO item_outages(agent_id, since) VALUES (?,?)",
                    (r["agent_id"], r["accept_by"]),
                )
                posts += await self._next(c, r, "missed", now, down)
            for r in await _all(
                c,
                "SELECT * FROM item_turns WHERE ended_at IS NULL AND finish_by <= ?",
                (iso(now),),
            ):
                posts += await self._next(c, r, "expired", now, down)
            await self._outage_alerts(c, now)
        await self.publish(posts)

    async def _stand_down(self, c: aiosqlite.Connection, now: datetime) -> None:
        """Switched off in the middle of a turn: nobody owns anything, and nobody is told."""
        for r in await _all(c, "SELECT * FROM item_turns WHERE ended_at IS NULL"):
            await self._end(c, r, "withdrawn", now)
            item = await store.get(c, r["item_id"])
            if item is not None and item.state in ("assigned", "owned"):
                await store.move(c, item.id, "open", HUB, now)

    # ---- agents that do not answer -----------------------------------------------------------------------
    async def _seen_again(self, c: aiosqlite.Connection, now: datetime) -> None:
        for r in await _all(
            c,
            "SELECT o.agent_id FROM item_outages o JOIN presence p ON p.agent_id=o.agent_id WHERE p.heartbeat_at > o.since",
        ):
            await c.execute("DELETE FROM item_outages WHERE agent_id=?", (r["agent_id"],))
            alias = await _one(
                c,
                "SELECT item_id FROM item_aliases WHERE source='system' AND outside_id=?",
                (_outage_alias(r["agent_id"])[1],),
            )
            if alias:
                await store.cancel_queued(c, alias["item_id"], now, "recovered")

    async def _outage_alerts(self, c: aiosqlite.Connection, now: datetime) -> None:
        """One per outage, unless hub/delivery/unread.py or an alert it knows of has already told him."""
        known = await unread.outages(self.db)
        for r in await _all(
            c,
            "SELECT * FROM item_outages WHERE alerted_at IS NULL AND since <= ?",
            (iso(now - OUTAGE_ALERT),),
        ):
            agent_id = r["agent_id"]
            await c.execute(
                "UPDATE item_outages SET alerted_at=? WHERE agent_id=?", (iso(now), agent_id)
            )
            told = known.get(agent_id, {}).get("alerted")
            if told or await unread._said_elsewhere(self.db, agent_id, r["since"]):  # noqa: SLF001
                continue
            seen = store.Seen(kind="system", aliases=(_outage_alias(agent_id),), seen_at=now)
            item_id = (await store.upsert(c, seen, now)).item_id
            assert item_id is not None  # the hub's own items are never purged
            who = await unread._label(self.db, agent_id)  # noqa: SLF001
            text = f"{who} does not answer. What it should have looked at goes to the next agent."
            waits = attention.quiet_until(now) or now
            await self.sender.put(
                c,
                item_id,
                Notice(
                    "alarm",
                    r["since"],
                    text,
                    "now",
                    False,
                    waits,
                    waits + plan.KEEP,
                    bare=f"{agent_id} does not answer",  # its id on the hub, not the name it gave itself
                ),
                now,
            )

    # ---- what an agent saw -------------------------------------------------------------------------------
    async def report(
        self, ctx: AuthContext, aliases: list[Alias], kind: str, note: str, now: datetime
    ) -> dict[str, Any]:
        """Known = it is on the board, only the note is added. New = somebody else looks at it, or he reads of it in the digest.
        Only from agents of the hub's own machines: the collectors write to the board themselves (hub/items/store.py)."""
        if ctx.tier not in INSIDE:
            raise _no(403, "forbidden", "only agents on the hub's own machines report items")
        if kind not in REPORT_KINDS:
            raise _no(422, "bad_kind", f"kind is one of {', '.join(sorted(REPORT_KINDS))}")
        ids = [_alias(a) for a in aliases]
        what = {"report": _said(note, "note", NOTE_MAX), "budget": ctx.door_id or ctx.agent_id}
        if not ids and not what["report"]:
            raise _no(422, "bad_text", "say what you saw, or give an id")
        down = await self.known_down(now)
        async with self.db.write() as c:
            await self._report_budget(c, what["budget"], now)
            known = None
            for alias in ids:
                known = known or await _one(
                    c, "SELECT item_id FROM item_aliases WHERE source=? AND outside_id=?", alias
                )
            if known:
                item_id = await self._learn(c, known["item_id"], ids, now)
            else:
                seen = store.Seen(
                    kind=kind,
                    aliases=tuple(ids[:1]),
                    seen_at=LONG_AGO,  # whatever a source says later is newer
                    outside=True,
                    detail={"reported": True},
                )
                item_id = (await store.upsert(c, seen, now)).item_id
                if item_id:
                    await self._learn(c, item_id, ids[1:], now)
            posts = []
            if item_id:
                await store.note(c, item_id, ctx.agent_id, what, now)
                if not known:
                    posts = await self._hand_on(c, item_id, now, down)
        await self.publish(posts)
        if "hub:read" not in ctx.scopes:
            # anybody a mail went to knows its id: whether it is on his board is only for one that may read
            return {"item_id": None, "known": None}
        return {"item_id": item_id, "known": known is not None or item_id is None}

    async def _hand_on(
        self, c: aiosqlite.Connection, item_id: str, now: datetime, down: set[str]
    ) -> list[Post]:
        """A thing only an agent has seen so far. Without an id nobody could look it up: the note itself goes to him."""
        item = await store.get(c, item_id)
        if item is not None and item.state == "candidate":
            if await self.mode() == "on":
                by, note = await _reported(c, item_id)
                bare = "an agent saw something"
                await self._tell_him(c, item, "handover", f"{by} saw: {note}", bare, False, now)
            return []
        rows = await _all(c, "SELECT source FROM item_aliases WHERE item_id=?", (item_id,))
        needs = {NEEDS[r["source"]] for r in rows if r["source"] in NEEDS}
        return await self.assign(c, item_id, needs, now, down)

    async def _learn(
        self, c: aiosqlite.Connection, item_id: str, ids: list[Alias], now: datetime
    ) -> str:
        """The other id of a mail. Never a second id of one kind, never one that belongs to another item, and never a mail's id on
        something else: an agent's word must not make two things one, or the hub would take the second for old news."""
        rows = await _all(c, "SELECT source FROM item_aliases WHERE item_id=?", (item_id,))
        have = {r["source"] for r in rows}
        for alias in ids:
            taken = await _one(
                c, "SELECT 1 FROM item_aliases WHERE source=? AND outside_id=?", alias
            )
            if (
                alias[0] in MAIL_IDS
                and alias[0] not in have
                and have <= set(MAIL_IDS)
                and not taken
            ):
                await store.attach(c, item_id, [alias], now)
                have.add(alias[0])
        return item_id

    async def _report_budget(self, c: aiosqlite.Connection, who: str, now: datetime) -> None:
        rows = await _all(
            c,
            "SELECT at FROM item_changes WHERE at > ? AND json_extract(what,'$.budget')=? ORDER BY at",
            (iso(now - timedelta(hours=1)), who),
        )
        if len(rows) >= REPORTS_PER_H:
            free = datetime.fromisoformat(rows[0]["at"]) + timedelta(hours=1)
            raise RateLimited(f"{REPORTS_PER_H} reports an hour", (free - now).total_seconds())

    # ---- Ayman -------------------------------------------------------------------------------------------
    async def owner_acted(self, item_id: str, now: datetime) -> None:
        """He dealt with it: closed, quiet, and its owner is told to stop. The caller has checked that it is him."""
        async with self.db.write() as c:
            merged = await _one(c, _KEPT, (item_id,))
            await store.owner_acted(c, merged["item_id"] if merged else item_id, now)
            posts = await self._settle(c, now)
        await self.publish(posts)

    async def match_owner_reply(self, text: str) -> str | None:
        """The item whose number his answer carries. None when it carries none, or more than one. What he quoted or pasted is not
        his."""
        said = {m.upper() for m in _SHORT.findall(own_words(text))}
        if not said:
            return None
        rows = await self.db.fetchall(
            "SELECT id AS told, id FROM items WHERE kind != 'system' UNION ALL"
            " SELECT json_extract(what,'$.merged'), item_id FROM item_changes"
            " WHERE json_extract(what,'$.merged') IS NOT NULL"
        )
        found = {r["id"] for r in rows if r["told"][-6:] in said}
        return found.pop() if len(found) == 1 else None

    async def second_opinion(self, ctx: AuthContext, item_id: str, now: datetime) -> str | None:
        """Another reviewer for a recording that has had one. Returns who was asked, or None: he is told so in the digest."""
        if not trust.is_owner(ctx):
            raise _no(403, "forbidden", "only Ayman asks for a second opinion")
        if await self.mode() != "on":
            raise _no(409, "not_on", "nobody can be asked: owners are not switched on")
        down = await self.known_down(now)
        async with self.db.write() as c:
            posts = await self._settle(c, now)
            item = await store.get(c, item_id)
            turns = await _all(
                c,
                "SELECT purpose, needs FROM item_turns WHERE item_id=? AND result='finished' ORDER BY turn",
                (item_id,),
            )
            if item is None or not store.has_recording(item) or item.state != "closed" or not turns:
                raise _no(
                    409, "no_first", "only a recording whose first review is done has a second"
                )
            if any(t["purpose"] == "second" for t in turns):
                raise _no(409, "has_second", "it has had its second opinion")
            await store.note(c, item_id, OWNER, {"first_opinion": item.outcome}, now)
            await store.move(c, item_id, "open", OWNER, now)
            needs = json.loads(turns[0]["needs"])
            posts += await self._give(c, item, needs, now, down, "second")
            asked = await _one(c, "SELECT owner_id FROM items WHERE id=?", (item_id,))
        await self.publish(posts)
        return asked["owner_id"] if asked else None

    async def routes(self, ctx: AuthContext) -> dict[str, list[dict[str, Any]]]:
        _his(ctx)
        out: dict[str, list[dict[str, Any]]] = {}
        for r in await self.db.fetchall("SELECT * FROM item_routes ORDER BY area, position"):
            out.setdefault(r["area"], []).append(
                {"agent_id": r["agent_id"], "can": json.loads(r["can"])}
            )
        return out

    async def set_routes(self, ctx: AuthContext, area: str, routes: list[Route]) -> None:
        """The whole list of one area, in the order they are asked. Empty = the area uses '*' again."""
        _his(ctx)
        if area != "*" and not _WORD.fullmatch(area):
            raise _no(422, "bad_area", "an area is one word in small letters, or *")
        if len({r.agent_id for r in routes}) != len(routes):
            raise _no(422, "bad_routes", "an agent is on a list once")
        if any(not _WORD.fullmatch(w) for r in routes for w in r.can):
            raise _no(422, "bad_routes", "what an agent can do is a list of single words")
        async with self.db.write() as c:
            for r in routes:
                if not await _one(
                    c, "SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (r.agent_id,)
                ):
                    raise _no(404, "no_agent", "an agent on this list is not registered")
            await c.execute("DELETE FROM item_routes WHERE area=?", (area,))
            for i, r in enumerate(routes, 1):
                await c.execute(
                    "INSERT INTO item_routes(area, position, agent_id, can) VALUES (?,?,?,?)",
                    (area, i, r.agent_id, json.dumps(sorted(r.can))),
                )
            agents = [r.agent_id for r in routes]
            await audit(c, ctx.agent_id, "items.routes", area, {"agents": agents})


# ---- small checks ----------------------------------------------------------------------------------
async def _reported(c: aiosqlite.Connection, item_id: str) -> tuple[str, str]:
    """Who told the hub of it first, and in what words."""
    row = await _one(
        c,
        "SELECT actor, json_extract(what,'$.report') AS note FROM item_changes WHERE item_id=?"
        " AND json_extract(what,'$.report') IS NOT NULL ORDER BY id LIMIT 1",
        (item_id,),
    )
    return (row["actor"], row["note"]) if row else ("an agent", "")


def _his(ctx: AuthContext) -> None:
    """Not an agent with admin rights either: whoever sets the list could give itself every item."""
    if not trust.is_owner(ctx):
        raise _no(403, "forbidden", "only Ayman sets who is asked")


def _token_ok(row: aiosqlite.Row, token: str) -> bool:
    return bool(row["token_hash"]) and hmac.compare_digest(row["token_hash"], hash_token(token))


def _outage_alias(agent_id: str) -> Alias:
    return "system", f"outage:{agent_id}"


def _said(text: str, name: str, limit: int) -> str:
    """An agent's words on one line. A secret or a hidden character refuses them."""
    one = " ".join(text.split())
    if len(one) > limit:
        raise _no(422, "bad_text", f"{name} is one line of at most {limit} characters")
    if write_guard.scan(one):
        raise _no(422, "bad_text", f"{name} holds a secret or a hidden character: leave it out")
    return one


def _alias(alias: Alias) -> Alias:
    source, outside_id = alias[0], alias[1].strip()
    if source not in REPORT_SOURCES or not 0 < len(outside_id) <= ALIAS_MAX:
        raise _no(
            422, "bad_id", f"an id is [source, id]; source: {', '.join(sorted(REPORT_SOURCES))}"
        )
    if source == "message_id":  # as the header has it, whether or not the agent kept the brackets
        outside_id = f"<{outside_id.strip('<>')}>"
    if source == "flight":
        number, _, day = outside_id.partition("|")
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", day):
            raise _no(422, "bad_id", "a flight is NUMBER|YYYY-MM-DD, the local date it leaves")
        return store.flight_alias(number, day)
    return source, outside_id


def _cleaned(target: str) -> str:
    """All of its words: what he is asked must be what he says yes to."""
    text = unicodedata.normalize("NFKC", target).casefold()
    return " ".join("".join(ch for ch in text if not is_invisible(ch)).split())


def normalized(target: str) -> str:
    """One recipient or thing, written one way: `Pat <PAT@Example.test>` is `pat@example.test`, `+1 (555) 010-0000` its digits."""
    text = _cleaned(target)
    if found := _ADDRESS.findall(text):
        if len(found) > 1 or text.count("@") > 1 or re.search(r"[,;]", text):
            raise _no(422, "bad_target", "one recipient per claim")
        text = found[0].rstrip(".")
    elif re.fullmatch(r"\+?[\d ().-]{7,}", text):
        text = re.sub(r"\D", "", text)
    if not 0 < len(text) <= TARGET_MAX:
        raise _no(422, "bad_target", "say who or what the act is for")
    return text

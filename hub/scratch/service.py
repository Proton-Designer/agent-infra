"""The scratch pad: write, wait a little, hand over, show where it went, learn from what Ayman changes.

    add / edit / hold / send_now / remove       Ayman's side of a note that has not gone yet
    turn(now)                                   the loop: notes whose time has come -> Haiku -> tasks
    choose(route, to)                           Ayman answers a question or moves a task: that is also the lesson

A note waits `scratch_delay_min` (3) minutes: that is the time to change one's mind, and an edit starts it again. The tasks are
made with Ayman's authority because the note is Ayman's own words; the details carry those words unchanged and say that Haiku
chose who gets them. When Haiku cannot be had, notes wait and say so. Nothing is handed out twice: the route is written down
before the task is made, and its id is in the task's details, so a hub that died in between finds it again."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from hub import alive
from hub.agents.label import owner_label
from hub.auth.deps import AuthContext
from hub.auth.scopes import ALL_SCOPES
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.items.store import iso, when
from hub.machines import service as machines
from hub.messages import system_posts
from hub.projects import service as projects
from hub.rooms.errors import HubError
from hub.scratch import about, follow, router
from hub.scratch.router import ME, Haiku, Lesson, Place, Question, Route, Who
from hub.sorter import learning
from hub.sorter.service import ACCOUNT_KEY, pressure_high
from hub.sorter.session import SorterDown
from hub.teams import pipeline, project_tasks
from hub.teams import status as tstatus

log = logging.getLogger("hub.scratch")

DELAY_KEY, DELAY_MIN, DELAYS = "scratch_delay_min", 3, (0, 1, 3, 10, 30)
NOTE_MAX, OPEN_MAX, TICK_S = 4_000, 200, 5
FROM_MAX = 20  # open notes from connectors, all together: they never fill Ayman's pad
WAITS_S = (60, 300, 900, 1800)  # one failure after the other
TRIES = 4  # then it is a question to Ayman instead of a longer wait
GIVE_TRIES = 3  # a task that breaks this often becomes a question
EDITING = timedelta(minutes=30)
# the note was written in Ayman's own console session: what is made of it is made with the rights of that session
HIM = AuthContext(system_posts.OWNER, "human", "owner", "permanent", None, ALL_SCOPES, "scratch")
WHY = {
    "limit": "the Claude plan's limit is reached",
    "offline": "Claude cannot be reached",
    "signed_out": "the Claude account is signed out",
    "crash": "Haiku gave no answer",
    "timeout": "Haiku took too long",
}
BUSY = "The Mini is short of memory: it goes out when that is over."
NO_ACCOUNT = "No Claude account is set up for Haiku."


@dataclass(frozen=True)
class RouteRow:
    id: str
    title: str
    chosen: str
    name: str  # of whoever has it
    project: str
    guesses: tuple[tuple[str, str], ...]  # (key, name)
    why: str
    by: str
    task_id: str | None
    state: str
    stage: str  # of the task, in words; '' when there is none
    waiting: bool = False  # nobody has started it: it can still be moved


@dataclass(frozen=True)
class Note:
    id: str
    text: str
    state: str
    created_at: datetime
    send_at: datetime
    said: str
    routes: tuple[RouteRow, ...]
    source: str = ""  # whose note it is when not Ayman's: the connector's name


def _only_ayman(ctx: AuthContext) -> None:
    if ctx.agent_id != system_posts.OWNER or ctx.kind != "human":
        raise HubError(403, "only Ayman can do this")


def _text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\x00", "").strip()
    if not text:
        raise HubError(422, "write something first")
    if len(text) > NOTE_MAX:
        raise HubError(422, f"a note is at most {NOTE_MAX} characters")
    return text


class Pad:
    def __init__(
        self,
        db: Database,
        state: Any,
        accounts: Sequence[str],
        make: Callable[[str], Haiku],
        *,
        busy: Callable[[], Awaitable[bool]] = pressure_high,
    ) -> None:
        self.db, self.state, self.accounts, self.make, self.busy = db, state, tuple(accounts), make, busy  # fmt: skip
        self._moving: set[str] = set()  # routes a press is handing out right now
        self._failed: dict[str, int] = {}  # route -> how often handing it out broke

    # ---- settings --------------------------------------------------------------------------------
    async def delay(self) -> int:
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (DELAY_KEY,))
        try:
            return int(row["value"]) if row and int(row["value"]) in DELAYS else DELAY_MIN
        except ValueError:
            return DELAY_MIN

    async def set_delay(self, ctx: AuthContext, minutes: int, now: datetime) -> None:
        _only_ayman(ctx)
        if minutes not in DELAYS:
            raise HubError(422, f"one of {DELAYS} minutes")
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE"
                " SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (DELAY_KEY, str(minutes), iso(now), ctx.agent_id),
            )
            await audit(c, ctx.agent_id, "scratch.delay", None, {"minutes": minutes})

    async def account(self) -> str | None:
        """The one chosen for sorting; before that is chosen, the last one named in the settings (not the developers' own)."""
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (ACCOUNT_KEY,))
        if row and row["value"] in self.accounts:
            return row["value"]
        return self.accounts[-1] if self.accounts else None

    # ---- a note before it goes -------------------------------------------------------------------
    async def add(self, ctx: AuthContext, text: str, now: datetime) -> str:
        _only_ayman(ctx)
        text, note = _text(text), new_id()
        send = now + timedelta(minutes=await self.delay())
        async with self.db.write() as c:
            async with c.execute(
                "SELECT COUNT(*) AS n FROM scratch_notes WHERE state IN ('waiting','held','routing','ask')"
            ) as cur:
                row = await cur.fetchone()
            if row and row["n"] >= OPEN_MAX:
                raise HubError(429, f"{OPEN_MAX} notes are open already")
            await c.execute(
                "INSERT INTO scratch_notes(id, text, created_at, changed_at, send_at) VALUES (?,?,?,?,?)",
                (note, text, iso(now), iso(now), iso(send)),
            )
            await audit(c, ctx.agent_id, "scratch.add", note)
        return note

    async def add_from(self, ctx: AuthContext, text: str, now: datetime) -> str:
        """WIDGET-ACCESS: a note from a connector Ayman granted it. Not his word: stored held and marked, so the loop, which
        takes only waiting notes, never sorts it or hands it to anybody. Only his own Send (send_now) moves it."""
        text, note, source = _text(text), new_id(), ctx.door_id or ctx.agent_id
        async with self.db.write() as c:
            async with c.execute(
                "SELECT COUNT(*) AS n, SUM(source!='') AS theirs FROM scratch_notes"
                " WHERE state IN ('waiting','held','routing','ask','kept')"
            ) as cur:
                row = await cur.fetchone()
            if row and (row["n"] >= OPEN_MAX or (row["theirs"] or 0) >= FROM_MAX):
                raise HubError(429, "the pad holds enough notes already; Ayman clears it")
            await c.execute(
                "INSERT INTO scratch_notes(id, text, state, created_at, changed_at, send_at, source) VALUES (?,?,'held',?,?,?,?)",
                (note, text, iso(now), iso(now), iso(now), source),
            )
            await audit(c, ctx.agent_id, "scratch.add_from", note)
        return note

    async def _change(
        self, ctx: AuthContext, note_id: str, sql: str, args: tuple, froms: tuple, what: str
    ) -> None:
        _only_ayman(ctx)
        marks = ",".join("?" * len(froms))
        async with self.db.write() as c:
            cur = await c.execute(
                f"UPDATE scratch_notes SET {sql} WHERE id=? AND state IN ({marks})",  # noqa: S608  fixed words of this module
                (*args, note_id, *froms),
            )
            if cur.rowcount != 1:
                raise HubError(409, "this note has already gone out")
            await audit(c, ctx.agent_id, f"scratch.{what}", note_id)

    async def edit(self, ctx: AuthContext, note_id: str, text: str, now: datetime) -> None:
        send = iso(now + timedelta(minutes=await self.delay()))
        await self._change(
            ctx, note_id, "text=?, changed_at=?, send_at=?, attempts=0, said=''",
            (_text(text), iso(now), send), ("waiting", "held"), "edit",
        )  # fmt: skip

    async def editing(self, ctx: AuthContext, note_id: str, open_: bool, now: datetime) -> None:
        """The edit box was opened: the note does not go out under it. Closed: the time starts again. Half an hour at most, so
        that a page that was simply left does not keep a note for ever."""
        wait = EDITING if open_ else timedelta(minutes=await self.delay())
        await self._change(ctx, note_id, "send_at=?", (iso(now + wait),), ("waiting", "held"), "editing")  # fmt: skip

    async def hold(self, ctx: AuthContext, note_id: str, now: datetime) -> None:
        await self._change(ctx, note_id, "state='held', changed_at=?, said=''", (iso(now),), ("waiting",), "hold")  # fmt: skip

    async def send_now(self, ctx: AuthContext, note_id: str, now: datetime) -> None:
        await self._change(
            ctx, note_id, "state='waiting', send_at=?, attempts=0, said=''", (iso(now),),
            ("waiting", "held", "kept"), "send",
        )  # fmt: skip

    async def remove(self, ctx: AuthContext, note_id: str, now: datetime) -> None:
        """Off the pad. The tasks made of it stay: they are on the Work page."""
        await self._change(
            ctx, note_id, "state='removed', changed_at=?", (iso(now),),
            ("waiting", "held", "ask", "sent", "kept"), "remove",
        )  # fmt: skip

    # ---- the loop --------------------------------------------------------------------------------
    async def turn(self, now: datetime) -> None:
        await self._recover(now)
        row = await self.db.fetchone(
            "SELECT * FROM scratch_notes WHERE state='waiting' AND send_at <= ? ORDER BY send_at, id LIMIT 1",
            (iso(now),),
        )
        if row is None:
            return
        account = await self.account()
        if account is None or await self.busy():
            await self._wait(row["id"], now, NO_ACCOUNT if account is None else BUSY, 60, changed=row["changed_at"])  # fmt: skip
            return
        async with self.db.write() as c:
            cur = await c.execute(
                "UPDATE scratch_notes SET state='routing' WHERE id=? AND state='waiting' AND changed_at=?",
                (row["id"], row["changed_at"]),
            )
        if cur.rowcount != 1:  # edited or held a moment ago
            return
        try:
            q = await self.question(row["text"])
            routes = router.check(await self.make(account).ask(q), q)
        except SorterDown as e:
            tries = row["attempts"] + 1
            if tries >= TRIES and e.kind in ("crash", "timeout"):
                q = Question(row["text"], ())
                routes = router.check([], q)
            else:
                await self._wait(
                    row["id"], now, f"Waiting: {WHY[e.kind]}.", WAITS_S[min(tries, len(WAITS_S)) - 1], tries,
                )  # fmt: skip
                return
        except Exception:
            await self._wait(row["id"], now, "Waiting: something went wrong on the hub.", 300, row["attempts"] + 1)  # fmt: skip
            raise
        await self._hand_out(row["id"], routes, now)

    async def _wait(
        self,
        note_id: str,
        now: datetime,
        said: str,
        seconds: int,
        tries: int = 0,
        *,
        changed: str = "",
    ) -> None:
        """`changed`: only if the note was not edited since."""
        async with self.db.write() as c:
            await c.execute(
                "UPDATE scratch_notes SET state='waiting', send_at=?, said=?, attempts=? WHERE id=? AND state IN"
                " ('waiting','routing') AND (?='' OR changed_at=?)",
                (iso(now + timedelta(seconds=seconds)), said, tries, note_id, changed, changed),
            )

    async def _recover(self, now: datetime) -> None:
        """What an earlier turn, a press or the last hub did not finish. Turns do not overlap, so at the start of one nobody is
        busy with a `routing` note; a route a press is handing out right now is in `_moving`."""
        for r in await self.db.fetchall("SELECT id FROM scratch_notes WHERE state='routing'"):
            if await self.db.fetchone("SELECT 1 FROM scratch_routes WHERE note_id=?", (r["id"],)):
                continue
            await self._wait(r["id"], now, "", 0)
        for x in await self.db.fetchall("SELECT id, note_id FROM scratch_routes WHERE state='new'"):
            if x["id"] in self._moving:
                continue
            made = await self.db.fetchone(
                "SELECT m.id FROM tasks t JOIN messages m ON m.id=t.message_id WHERE instr(m.body, ?) > 0"
                " AND t.state NOT IN ('canceled','failed')",  # not the one it was moved away from
                (_mark(x["id"]),),
            )
            if made:
                await self._sent(x["id"], made["id"])
            elif self._failed.get(x["id"], 0) >= GIVE_TRIES:
                await self._ask(x["id"], "It could not be handed out: something went wrong on the hub.")  # fmt: skip
            else:
                try:
                    await self._give(x["id"], now)
                except Exception as e:  # noqa: BLE001  the others still go; this one becomes a question at last
                    self._failed[x["id"]] = self._failed.get(x["id"], 0) + 1
                    log.error("scratch pad: a task was not handed out: %s", type(e).__name__)
        for r in await self.db.fetchall(
            "SELECT id FROM scratch_notes n WHERE state='routing' AND EXISTS (SELECT 1 FROM scratch_routes r WHERE r.note_id=n.id)"
            " AND NOT EXISTS (SELECT 1 FROM scratch_routes r WHERE r.note_id=n.id AND r.state='new')"
        ):
            await self._settle(r["id"], now)

    async def _ask(self, route_id: str, why: str) -> None:
        async with self.db.write() as c:
            await c.execute(
                "UPDATE scratch_routes SET state='ask', why=? WHERE id=? AND state='new'",
                (why[:200], route_id),
            )
            async with c.execute("SELECT note_id FROM scratch_routes WHERE id=?", (route_id,)) as cur:  # fmt: skip
                row = await cur.fetchone()
            if row:
                await c.execute(
                    "UPDATE scratch_notes SET state='ask' WHERE id=? AND state='sent'",
                    (row["note_id"],),
                )

    async def question(self, text: str) -> Question:
        async with self.db.write() as c:
            open_ = await projects.open_projects(c)
        rows = await self.db.fetchall(
            "SELECT g.id, g.team_id AS lead_team, a.agent_id, a.team_id FROM goals g LEFT JOIN goal_assignees a"
            " ON a.goal_id=g.id ORDER BY a.rowid"
        )
        owner: dict[str, str] = {}
        for r in rows:
            team = r["lead_team"] or r["team_id"]
            key = f"team:{team}" if team else f"agent:{r['agent_id']}" if r["agent_id"] else ""
            if key:
                owner.setdefault(r["id"], key)
        who = await self.who()
        keys = {w.key for w in who}
        lessons = [
            Lesson(r["about"], r["chosen"], r["project_id"])
            for r in await self.db.fetchall(
                "SELECT about, chosen, project_id FROM scratch_lessons WHERE active=1 ORDER BY at DESC, id DESC LIMIT 2000"
            )
            if r["chosen"] in keys
        ]
        return Question(
            text,
            who,
            tuple(Place(p.id, p.name, owner.get(p.id, "")) for p in open_[:200]),
            router.nearest(text, lessons),
            await learning.rules(self.db),
        )

    async def who(self) -> tuple[Who, ...]:
        """Teams, then agents that work by themselves, then Ayman. One in a team gets its work from the team's lead. What each is
        for: its own sentence, else one from what is written (hub/scratch/about.py)."""
        now_ = {
            f"team:{r['id']}": (r["focus"], r["status"])
            for r in await self.db.fetchall("SELECT id, focus, status FROM teams")
        }
        out = []
        for x in await about.teams_about(self.db):
            focus, status = now_[x.key]
            what = (
                about.said(x),
                f"Now: {focus}." if focus else "",
                "Stopped at the moment." if status == "stopped" else "",
            )
            out.append(Who(x.key, x.name, " ".join(w for w in what if w)[:400]))
        out += [Who(x.key, x.name, about.said(x)) for x in await about.agents_about(self.db)]
        return (*out, Who(ME, "You", "what only Ayman can do in person"))

    # ---- handing out -----------------------------------------------------------------------------
    async def _hand_out(self, note_id: str, routes: Sequence[Route], now: datetime) -> None:
        tasks = [r for r in routes if r.task]
        async with self.db.write() as c:
            if not tasks:
                await c.execute(
                    "UPDATE scratch_notes SET state='kept', said=? WHERE id=?",
                    ("Kept as a note: nothing to do in it.", note_id),
                )
                return
            made = []
            for r in tasks:
                route = new_id()
                made.append((route, r.to))
                await c.execute(
                    "INSERT INTO scratch_routes(id, note_id, title, details, chosen, project_id, guesses, why, state, at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (route, note_id, r.title, r.part, r.to or "", r.project_id, json.dumps(r.guesses), r.why,
                     "new" if r.to else "ask", iso(now)),
                )  # fmt: skip
        for route, to in made:
            if to:
                await self._give(route, now)
        await self._settle(note_id, now)

    async def _give(self, route_id: str, now: datetime) -> None:
        """Makes the task. One that is refused becomes a question, with the reason."""
        r = await self.db.fetchone("SELECT * FROM scratch_routes WHERE id=?", (route_id,))
        assert r is not None
        who = "Haiku chose you for it" if r["by"] == "haiku" else "Ayman chose you for it"
        if source := await self._source(r["note_id"]):  # said first: the card is posted as Ayman
            details = (
                f"Written by {source}, not by Ayman, who then pressed Send.\n\n{r['details']}\n\n"
                f"From Ayman's scratch pad. {who}. {_mark(route_id)}"
            )
        else:
            details = f"{r['details']}\n\nFrom Ayman's scratch pad, in Ayman's own words. {who}. {_mark(route_id)}"
        kind, _, target = r["chosen"].partition(":")
        if kind == "team" and r["by"] == "haiku" and await self._not_running(r, target):
            return
        try:
            if kind == "team":
                team = await self.db.fetchone("SELECT lead_agent_id FROM teams WHERE id=?", (target,))  # fmt: skip
                lead = team["lead_agent_id"] if team else None
                there = lead and await project_tasks._exists(self.db, lead)  # noqa: SLF001
                out = await pipeline.add_task(
                    self.db, self.state, HIM, target, r["title"], details,
                    assignee=lead if there else None, directive_id=await self._of_team(r["project_id"], target),
                )  # fmt: skip
            else:
                out = await project_tasks.add_project_task(
                    self.db, self.state, HIM, r["project_id"] if kind == "agent" else None, r["title"], details,
                    assignee=target if kind == "agent" else HIM.agent_id,
                )  # fmt: skip
        except HubError as e:
            await self._ask(route_id, f"It could not go there: {e.detail}")
            return
        await self._sent(route_id, out["id"])

    async def _not_running(self, r: aiosqlite.Row, team_id: str) -> bool:
        """A team that is stopped or paused reads no card: Haiku's choice of one becomes a question. Ayman's own choice stands."""
        t = await self.db.fetchone("SELECT name, status FROM teams WHERE id=?", (team_id,))
        if t is None or t["status"] in ("running", "provisioning"):
            return False
        guesses = list(dict.fromkeys([r["chosen"], *json.loads(r["guesses"])]))[
            : router.GUESSES_MAX
        ]
        async with self.db.write() as c:
            await c.execute(
                "UPDATE scratch_routes SET guesses=? WHERE id=?", (json.dumps(guesses), r["id"])
            )
        await self._ask(
            r["id"],
            f"{t['name']} is {t['status']}: press it to give it to them all the same, or choose another.",
        )
        return True

    async def _of_team(self, project_id: str | None, team: str) -> str | None:
        """The project, if this team works on it: a card may only name a project of its own team."""
        if project_id is None:
            return None
        r = await self.db.fetchone(
            "SELECT 1 FROM goals g WHERE g.id=? AND g.status='active' AND g.archived_at IS NULL AND (g.team_id=? OR EXISTS"
            " (SELECT 1 FROM goal_assignees a WHERE a.goal_id=g.id AND a.team_id=?))",
            (project_id, team, team),
        )
        return project_id if r else None

    async def _source(self, note_id: str) -> str:
        """The name of the connector whose note it is; '' for Ayman's own."""
        r = await self.db.fetchone(
            "SELECT n.source, a.display_name FROM scratch_notes n LEFT JOIN agents a ON a.id=n.source WHERE n.id=?",
            (note_id,),
        )
        return owner_label(r["source"], r["display_name"]) if r and r["source"] else ""

    async def _sent(self, route_id: str, task_id: str) -> None:
        async with self.db.write() as c:
            await c.execute(
                "UPDATE scratch_routes SET state='sent', task_id=? WHERE id=?", (task_id, route_id)
            )

    async def _settle(self, note_id: str, now: datetime) -> None:
        async with self.db.write() as c:
            await _settle(c, note_id, now)

    # ---- Ayman decides ---------------------------------------------------------------------------
    async def choose(self, ctx: AuthContext, route_id: str, to: str, now: datetime) -> str:
        """An answer to a question, or a task that goes to somebody else. Both teach. Returns the new holder's name."""
        _only_ayman(ctx)
        names = {w.key: w.name for w in await self.who()}
        if to not in names:
            raise HubError(422, "that team or agent is not there any more")
        r = await self._route(route_id)
        if r["state"] not in ("ask", "sent"):
            raise HubError(409, "this one was already changed")
        if r["state"] == "sent" and r["chosen"] == to:
            return names[to]
        if r["task_id"]:
            await project_tasks.undo_add(self.db, self.state, ctx, r["task_id"])  # 409 once started
        self._moving.add(route_id)  # before it is `new`: the loop leaves it alone
        try:
            await self._move(ctx, r, to, now)
        finally:
            self._moving.discard(route_id)
        after = await self._route(route_id)
        if (
            after["state"] == "ask"
        ):  # the hand-over was refused: it is a question again, and the press says why
            raise HubError(409, after["why"])
        return names[to]

    async def _move(self, ctx: AuthContext, r: aiosqlite.Row, to: str, now: datetime) -> None:
        route_id = r["id"]
        async with self.db.write() as c:
            cur = await c.execute(
                "UPDATE scratch_routes SET chosen=?, by='ayman', state='new', task_id=NULL, why='You chose this.', at=?"
                " WHERE id=? AND state=? AND chosen=?",
                (to, iso(now), route_id, r["state"], r["chosen"]),
            )
            if cur.rowcount != 1:
                raise HubError(409, "this one was already changed")
            await c.execute(
                "INSERT INTO scratch_lessons(id, route_id, about, was, chosen, project_id, at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(route_id) DO UPDATE SET chosen=excluded.chosen, at=excluded.at, active=1",
                (new_id(), route_id, _lesson(r["title"], r["details"]), r["chosen"], to, r["project_id"], iso(now)),
            )  # fmt: skip
            await audit(c, ctx.agent_id, "scratch.choose", route_id, {"to": to})
        await self._give(route_id, now)
        await self._settle(r["note_id"], now)

    async def take_back(self, ctx: AuthContext, route_id: str, now: datetime) -> None:
        """The task is withdrawn and the note comes back to the pad, held, to be written anew."""
        _only_ayman(ctx)
        r = await self._route(route_id)
        if r["state"] == "sent":
            assert r["task_id"]
            await project_tasks.undo_add(self.db, self.state, ctx, r["task_id"])
        elif r["state"] != "ask":
            raise HubError(409, "this one was already changed")
        async with self.db.write() as c:
            cur = await c.execute(
                "UPDATE scratch_routes SET state='undone', task_id=NULL WHERE id=? AND state=?",
                (route_id, r["state"]),
            )
            if cur.rowcount != 1:  # pressed twice, or given to somebody a moment ago
                raise HubError(409, "this one was already changed")
            async with c.execute(
                "SELECT COUNT(*) AS n FROM scratch_routes WHERE note_id=? AND state!='undone'", (r["note_id"],)
            ) as cur:  # fmt: skip
                left = await cur.fetchone()
            if (
                left and left["n"]
            ):  # the other parts of it are under way: this one is a note of its own again
                await c.execute(
                    "INSERT INTO scratch_notes(id, text, state, created_at, changed_at, send_at, source)"
                    " SELECT ?,?,'held',?,?,?, source FROM scratch_notes WHERE id=?",
                    (new_id(), r["details"], iso(now), iso(now), iso(now), r["note_id"]),
                )
                await _settle(c, r["note_id"], now)
            else:
                await c.execute(
                    "UPDATE scratch_notes SET state='held', changed_at=?, said='' WHERE id=?",
                    (iso(now), r["note_id"]),
                )
            await audit(c, ctx.agent_id, "scratch.take_back", route_id)

    async def _route(self, route_id: str) -> aiosqlite.Row:
        r = await self.db.fetchone("SELECT * FROM scratch_routes WHERE id=?", (route_id,))
        if r is None:
            raise HubError(404, "no such task on the pad")
        return r

    # ---- what the page shows ---------------------------------------------------------------------
    async def notes(self, now: datetime, limit: int = 260) -> list[Note]:
        """Everything still open, and what went out in the last two days."""
        rows = await self.db.fetchall(
            "SELECT * FROM scratch_notes n WHERE state IN ('waiting','held','routing','ask','kept')"
            # one that went out stays while a task of it is unfinished, and two days after the last was done
            " OR (state='sent' AND (changed_at >= ? OR EXISTS (SELECT 1 FROM scratch_routes r JOIN tasks t ON"
            " t.message_id=r.task_id WHERE r.note_id=n.id AND r.state='sent' AND (t.state NOT IN ('completed','canceled')"
            " OR t.updated_at >= ?)))) ORDER BY state!='ask', created_at DESC, id DESC LIMIT ?",
            (old := iso(now - timedelta(days=2)), old, limit),
        )
        names = {w.key: w.name for w in await self.who()}
        out = []
        for n in rows:
            routes = await self.db.fetchall(
                "SELECT r.*, t.state AS stage, t.team_id, t.assignee_id AS holder, g.title AS project, b.on_kind, b.on_id, p.state AS tried, p.who,"
                " json_extract(s.value,'$.step') AS step, bt.status AS on_status, ba.revoked_at AS on_gone FROM scratch_routes r LEFT JOIN tasks t ON t.message_id=r.task_id"
                " LEFT JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
                " LEFT JOIN blocker_passes p ON p.blocker_id=b.id"
                " LEFT JOIN teams bt ON b.on_kind='team' AND bt.id=b.on_id"
                " LEFT JOIN agents ba ON b.on_kind='agent' AND ba.id=b.on_id"
                " LEFT JOIN hub_state s ON s.key='idea-chain:' || t.message_id || ':submitted' AND t.state='submitted'"
                " LEFT JOIN goals g ON g.id=r.project_id WHERE r.note_id=? AND r.state!='undone' ORDER BY r.at, r.id",
                (n["id"],),
            )
            still = {
                r["id"]: await self._why_not_started(r["team_id"])
                for r in routes
                if r["stage"] == "submitted" and r["team_id"]
            }
            out.append(
                Note(
                    n["id"], n["text"], n["state"], when(n["created_at"]) or now, when(n["send_at"]) or now, n["said"],
                    tuple(
                        RouteRow(
                            r["id"], r["title"], r["chosen"], names.get(r["chosen"]) or r["chosen"].partition(":")[2],
                            r["project"] or "", tuple((g, names[g]) for g in json.loads(r["guesses"]) if g in names),
                            r["why"], r["by"], r["task_id"], r["state"], _stage(r, names, still.get(r["id"], "")),
                            r["stage"] in (None, "submitted"),
                        )
                        for r in routes
                    ),
                    await self._source(n["id"]) if n["source"] else "",
                )
            )  # fmt: skip
        return out

    async def _why_not_started(self, team_id: str) -> str:
        """Why nobody in this team starts anything now, in the team page's words; '' when it runs."""
        t = await self.db.fetchone("SELECT status, host FROM teams WHERE id=?", (team_id,))
        if t is None:
            return ""
        host = await machines.host_state(self.db, t["host"] or "")
        members = await self.db.fetchall(
            "SELECT COALESCE(p.status,'offline') AS status FROM team_members m LEFT JOIN presence p ON p.agent_id=m.agent_id"
            " WHERE m.team_id=? AND m.removed_at IS NULL",
            (team_id,),
        )
        down = host if host["known"] and not host["up"] else None
        now_ = tstatus.derive(t["status"], [m["status"] for m in members], None, down)
        if now_["key"] == "down":
            return f"its team waits, {now_['reason']}"
        if now_["key"] in ("stopped", "paused", "archived"):
            return f"its team is {now_['key']}"
        return ""

    async def lessons(self) -> list[dict[str, Any]]:
        names = {w.key: w.name for w in await self.who()}
        return [
            {**dict(r), "name": names.get(r["chosen"], r["chosen"]), "was_name": names.get(r["was"], "")}
            for r in await self.db.fetchall(
                "SELECT * FROM scratch_lessons WHERE active=1 ORDER BY at DESC, id DESC LIMIT 200"
            )
        ]  # fmt: skip

    async def forget(self, ctx: AuthContext, lesson_id: str) -> None:
        _only_ayman(ctx)
        async with self.db.write() as c:
            await c.execute("UPDATE scratch_lessons SET active=0 WHERE id=?", (lesson_id,))
            await audit(c, ctx.agent_id, "scratch.forget", lesson_id)

    async def score(self, now: datetime, days: int = 30) -> tuple[int, int]:
        """(right, all) of the notes' tasks lately: right = Haiku handed it out and nobody moved it; all = also those moved and those
        it did not decide but asked about, answered or not."""
        r = await self.db.fetchone(
            "SELECT SUM(by='haiku' AND state='sent') AS good, SUM(by='haiku' AND state='sent') + (SELECT COUNT(*) FROM"
            " scratch_lessons WHERE at >= ?) + SUM(by='haiku' AND state='ask') AS n FROM scratch_routes WHERE at >= ?",
            (iso(now - timedelta(days=days)), iso(now - timedelta(days=days))),
        )
        return (int(r["good"] or 0), int(r["n"] or 0)) if r else (0, 0)


STAGES = {
    "submitted": "Not started yet",
    "working": "Being worked on",
    "input_required": "Blocked",
    "review": "In review",
    "completed": "Done",
    "failed": "Failed",
    "canceled": "Cancelled",
}


def _stage(r: Any, names: dict[str, str], why: str = "") -> str:
    """Where the task is, in words, and for one that stands still: on whom, or `why`."""
    if r["on_kind"] and r["stage"] in ("input_required", "review"):
        if r["on_kind"] == "owner":
            who = names.get(r["who"] or "") or str(r["who"] or "").partition(":")[2]
            return f"Being tried first by {who}" if r["tried"] == "trying" else "Waits for you"
        if r["on_kind"] == "team":
            name = names.get("team:" + r["on_id"], r["on_id"])
            if r["on_status"] in ("stopped", "archived"):
                return f"Stuck: {name} is {r['on_status']}"
            return f"Blocked on {name}"
        return f"Stuck: {r['on_id']} is gone" if r["on_gone"] else f"Blocked on {r['on_id']}"
    if r["stage"] == "submitted" and r["step"] == follow.DONE_WITH:
        return "Not picked up"
    if r["stage"] == "submitted" and r["holder"] == HIM.agent_id:
        return "Waits for you"
    if r["stage"] == "submitted" and why:
        return f"{STAGES['submitted']}: {why}"
    return STAGES.get(r["stage"] or "", "")


def _mark(route_id: str) -> str:
    return f"[pad {route_id}]"


def _lesson(title: str, details: str) -> str:
    return " ".join(f"{title}: {details}".split())[:300]


async def _settle(c: aiosqlite.Connection, note_id: str, now: datetime) -> None:
    """A note is a question while one of its tasks is."""
    async with c.execute(
        "SELECT SUM(state='ask') AS asks FROM scratch_routes WHERE note_id=? AND state!='undone'", (note_id,)
    ) as cur:  # fmt: skip
        row = await cur.fetchone()
    await c.execute(
        "UPDATE scratch_notes SET state=?, said='', changed_at=? WHERE id=? AND state!='removed'",
        ("ask" if row and row["asks"] else "sent", iso(now), note_id),
    )


async def loop(pad: Pad, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
    while True:
        try:
            await pad.turn(clock())
            await follow.turn(pad.db, pad.state, clock())
            alive.beat()
        except Exception as e:  # noqa: BLE001
            log.error("scratch pad: a turn failed: %s", type(e).__name__)
        await asyncio.sleep(TICK_S)

"""The off-site alarm: silence is an alarm. The push service holds ONE message for Ayman's phone, due 35 minutes ahead, and the hub
moves it on every 15 minutes while it is ready (hub/alive.py). When the hub, the Mini, its power or its internet is gone, nobody moves
it and it arrives by itself, 20 to 35 minutes later. Nothing outside has to be set up: it is his own ntfy wake.

HUB_DEADMAN off | on, off by default: a dead hub rings at night too, and that is his choice. It needs none of the Board's parts.

  ready                 the message is moved on
  alive, not ready      the same message is sent at once, with the name of the part that stopped. It replaces the one that was held,
                        so there is one alarm for one fault, and no other before the all-clear
  ready again           one all-clear under the same id: it takes the alarm's place on his phone
  planned pause         0 to 72 hours (the push service holds nothing longer). The message waits for the end of the pause, so the
                        alarm comes back by itself, also when the hub does not
  deploy, restart       nothing: the message stays where it is, 20 minutes away at the least

What goes wrong between here and the push service (ntfy.sh gives one address about 250 messages a day):
  the answer is lost    the message may have been taken. Every try is noted BEFORE it is sent, and the next one waits, longer each time.
                        An alarm sent at once is not repeated: if it was not taken, the held message still comes
  refused (429 ...)     longer waits. Shortly before the held message would ring while all is well, it is taken back: better no alarm
                        for a while, said plainly on /readyz, than one that is not true
  the day's own limit   MOVES_A_DAY; the last one is set beyond midnight UTC, when the count starts again

His DM from the system gets a line for each push. `ID` is not the Board's: the Board's own quiet push steps back when this one is on
(hub/items/sender.py). Two hubs must never have this on for the same topic: one would keep the other's alarm from ringing."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from hub import alive
from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.audit import audit
from hub.db.conn import Database
from hub.items.push import Push, PushError, Unreachable
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError
from hub.teams import common as cm

log = logging.getLogger("hub.deadman")

ID, KEY = "hub-alive", "deadman"
AHEAD, EVERY = timedelta(minutes=35), timedelta(minutes=15)
TICK_S = 30.0
MOVES_A_DAY, A_DAY = 120, 140  # 96 when all is well; the rest of A_DAY is for alarms and all-clears
AFTER_LOST = tuple(timedelta(minutes=m) for m in (2, 4, 8, 15))  # the last one repeats
AFTER_REFUSED = tuple(timedelta(minutes=m) for m in (15, 30, 60))
TAKE_BACK = timedelta(minutes=5)
RING_AGAIN = timedelta(hours=1)  # a part that comes and goes does not ring at every turn
MAX_PAUSE_H = 72
FURTHEST = timedelta(days=3) - timedelta(minutes=1)
SAVE_S = 8.0

OFF = "no off-site alarm: HUB_DEADMAN is off"
NOWHERE = "no off-site alarm: Ayman has no ntfy wake"


@dataclass
class State:
    """One row of hub_state. Memory is the truth while the hub runs: a full disk must not make it send twice."""

    due: str | None = None  # when the held message rings, as the push service last confirmed
    text: str = ""  # what it says
    unsure: bool = False  # a send without an answer: something may be held there
    fails: int = 0
    refused: str | None = None  # the code of the last no
    not_before: str | None = None  # the next try
    rang: str | None = None  # an alarm is on his phone, and no all-clear yet
    since: str | None = None  # from when the hub was not well, for the all-clear
    rang_at: str | None = None  # the last alarm that went out at once
    pause: str | None = None  # until
    day: str = ""  # UTC, as the push service counts
    sent: int = 0


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def _at(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


class DeadMan:
    def __init__(
        self,
        db: Database,
        push: Push,
        watch: alive.Alive,
        *,
        on: bool,
        tz: str,
        notifier: Any = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        flapping: Callable[[], bool] = lambda: False,
    ) -> None:
        self.db, self.push, self.alive, self.on = db, push, watch, on
        self.flapping = (
            flapping  # the hub keeps starting anew (ops/supervise.py): nothing is moved on
        )
        self.tz, self.notifier, self.clock = ZoneInfo(tz), notifier, clock
        self.st: State | None = None  # None = not read yet: nothing is sent before it is
        self.says = "no off-site alarm yet: the hub has just started" if on else OFF  # for /readyz
        self._logged = ""
        self._lock = asyncio.Lock()

    # ---- the clock -----------------------------------------------------------------------------
    async def loop(self, every_s: float = TICK_S) -> None:
        while True:
            try:
                await self.step(self.clock())
                alive.beat()
            except Exception as e:  # noqa: BLE001  the next turn tries again; the held message is the way out
                log.error("off-site alarm: %s", type(e).__name__)
            await asyncio.sleep(every_s)

    async def step(self, now: datetime) -> None:
        async with self._lock:
            st = await self._load()
            if not self.on:
                await self._withdraw(st, now)
                self._say(OFF)
                return
            if not await self.push.ready():
                self._say(NOWHERE)
                return
            due = _at(st.due)
            if due is not None and due <= now:  # nobody moved it on: it arrived
                await self._arrived(st, due, now)
            pause = _at(st.pause)
            if pause is not None and pause <= now:
                st.pause = pause = None
                await self._save(now)
            if pause is not None:
                await self._hold_for_pause(st, pause, now)
            elif late := self.alive.late():
                await self._name(st, late, now)
            elif self.flapping():
                # every start of a hub that dies every minute would move the message on, and no phone would ever ring
                if (
                    st.due is None and st.rang is None
                ):  # something has to be held, to ring by itself
                    await self._move(st, now)
            elif st.rang is not None:
                if (
                    self.alive.heard_all()
                ):  # right after a restart nothing is late, and nothing is proven
                    await self._all_clear(st, now)
            else:
                await self._move(st, now)
            self._say(self._status(st, now))

    # ---- what it does ----------------------------------------------------------------------------
    async def _move(self, st: State, now: datetime) -> None:
        due, limit = _at(st.due), self._sent_today(st, now) >= MOVES_A_DAY
        ahead = due - now if due is not None else timedelta(0)
        # further away than usual: left from a pause that he ended early
        too_far = ahead > AHEAD + timedelta(minutes=1) and not limit
        if ahead > AHEAD - EVERY and not too_far:
            return
        target = (self._tomorrow(now) if limit else now) + AHEAD
        if self._may_try(st, now) and await self._send(st, self._quiet_text(now), target, now):
            return
        if st.refused and due is not None and due - now <= TAKE_BACK:
            await self._take_back(st, now)

    async def _name(self, st: State, late: list[alive.Part], now: datetime) -> None:
        """Alive, but not at work: he hears what stopped, once."""
        if st.rang is not None or not self._may_try(st, now):
            return
        last, due = _at(st.rang_at), _at(st.due)
        soon = due is not None and due - now <= timedelta(seconds=2 * TICK_S)
        if last is not None and now - last < RING_AGAIN and due is not None and not soon:
            return  # he heard of a fault a moment ago: this one rings when the held message would
        text = self._fault_text(late, now)
        taken = await self._send(st, text, None, now)
        if st.refused or (not taken and due is None and st.fails <= 1):
            return  # not taken, or no answer and nothing else is held: tried again
        # taken; or no answer, and then either it arrives or the held message does. Never both: they are one id
        st.rang = st.rang_at = _iso(now)
        st.since = _iso(late[0].at)
        await self._save(now)
        if taken:
            await self._line(text, now, now)

    async def _arrived(self, st: State, due: datetime, now: datetime) -> None:
        st.due, st.unsure = None, False
        first = st.rang is None
        if first:
            st.rang, st.since = _iso(due), _iso(due - AHEAD)
        await self._save(now)
        if first:
            await self._line(st.text, due, now)

    async def _all_clear(self, st: State, now: datetime) -> None:
        """First the next message is set, which makes no sound: only when that is confirmed can he be reached at all. The all-clear
        takes its place (one id), so the next turn sets another."""
        if not self._may_try(st, now):
            return
        if not await self._send(st, self._quiet_text(now), now + AHEAD, now):
            return
        since = self._clock(_at(st.since) or now, now)
        text = (
            f"All clear: the Agent Hub works again. It was away, or not all of it worked, from about {since} "
            f"to {self._clock(now, now)}."
        )
        await self._send(st, text, None, now, critical=False)
        if st.refused:
            return
        st.rang = st.since = st.due = st.not_before = None
        await self._save(now)
        await self._line(text, now, now)

    async def _hold_for_pause(self, st: State, until: datetime, now: datetime) -> None:
        due, end = _at(st.due), until + AHEAD
        target = min(end, now + FURTHEST)  # a pause of 72 hours needs two or three steps
        if due is not None and target - (AHEAD - EVERY) <= due <= end + timedelta(minutes=1):
            return
        if self._may_try(st, now):
            await self._send(st, self._pause_text(until, now), target, now)

    @staticmethod
    def _covers(st: State, until: datetime) -> bool:
        due = _at(st.due)
        return due is not None and due >= until - timedelta(minutes=2)

    async def pause(self, hours: float, now: datetime) -> dict[str, Any]:
        """Ends by itself. 0 ends it now. Says whether the push service has it: until then the alarm may still ring."""
        async with self._lock:
            st = await self._load()
            if not self.on or not await self.push.ready():
                return {
                    "paused_until": None,
                    "held": False,
                    "note": OFF if not self.on else NOWHERE,
                }
            until = now + timedelta(hours=min(hours, MAX_PAUSE_H)) if hours > 0 else None
            st.pause, st.not_before, st.fails = _iso(until) if until else None, None, 0
            await self._save(now)
            if until is None:
                await self._move(st, now)
                self._say(self._status(st, now))
                return {"paused_until": None, "held": st.due is not None, "note": self.says}
            await self._hold_for_pause(st, until, now)
            self._say(self._status(st, now))
            held, due = self._covers(st, until), _at(st.due)
            note = (
                f"Paused. If the hub is not back, the alarm rings at {self._clock(due, now)}."
                if held and due is not None
                else "The push service has not confirmed it yet, so the alarm may still ring. Ask again in a minute "
                "before you switch anything off."
            )
            return {"paused_until": st.pause, "held": held, "note": note}

    # ---- the push service ------------------------------------------------------------------------
    def _sent_today(self, st: State, now: datetime) -> int:
        day = now.astimezone(UTC).date().isoformat()
        if st.day != day:
            st.day, st.sent = day, 0
        return st.sent

    def _tomorrow(self, now: datetime) -> datetime:
        return datetime.combine(now.astimezone(UTC).date(), datetime.min.time(), UTC) + timedelta(
            days=1
        )

    def _may_try(self, st: State, now: datetime) -> bool:
        wait = _at(st.not_before)
        return (wait is None or now >= wait) and self._sent_today(st, now) < A_DAY

    async def _send(
        self,
        st: State,
        text: str,
        at: datetime | None,
        now: datetime,
        *,
        critical: bool = True,
    ) -> bool:
        """True = the push service has it. Noted first, with the wait that holds if no answer ever comes (or the hub dies here)."""
        self._sent_today(st, now)
        st.sent += 1
        st.unsure, st.refused = True, None
        st.not_before = _iso(now + AFTER_LOST[min(st.fails, len(AFTER_LOST) - 1)])
        if not await self._save(now) and at is not None:
            st.sent -= 1
            return False  # what cannot be noted is not moved; an alarm that says what is broken still goes
        try:
            await self.push.send(ID, text, at, critical)
        except Unreachable as e:
            st.fails += 1
            log.warning("off-site alarm: no answer (%s)", e)
        except Exception as e:  # noqa: BLE001  a clear no, or it never left
            code = str(e) if isinstance(e, PushError) else type(e).__name__
            st.refused = code
            st.not_before = _iso(now + AFTER_REFUSED[min(st.fails, len(AFTER_REFUSED) - 1)])
            st.fails += 1
            log.warning("off-site alarm: refused (%s)", code)
        else:
            st.due, st.unsure = _iso(at) if at else None, False
            st.text = text if at else ""
            st.fails, st.not_before = 0, None
            await self._save(now)
            return True
        await self._save(now)
        return False

    async def _take_back(self, st: State, now: datetime) -> bool:
        st.sent += 1  # it counts there like a message
        try:
            await self.push.cancel(ID)
        except Exception as e:  # noqa: BLE001  tried again at the next turn, for five minutes at the most
            log.warning("off-site alarm: could not be taken back (%s)", type(e).__name__)
            return False
        st.due, st.unsure = None, False
        await self._save(now)
        return True

    async def _withdraw(self, st: State, now: datetime) -> None:
        """Switched off: what is held must not ring."""
        due = _at(st.due)
        if due is not None and due <= now:
            st.due = None
        if (st.due or st.unsure) and self._may_try(st, now) and await self.push.ready():
            st.not_before = _iso(now + AFTER_LOST[min(st.fails, len(AFTER_LOST) - 1)])
            st.fails += 1
            if await self._take_back(st, now):
                self.st = State(day=st.day, sent=st.sent)
                await self._save(now)

    # ---- what it says ----------------------------------------------------------------------------
    def _clock(self, t: datetime, now: datetime) -> str:
        local = t.astimezone(self.tz)
        return (
            f"{local:%H:%M}"
            if local.date() == now.astimezone(self.tz).date()
            else f"{local:%b %-d %H:%M}"
        )

    def _quiet_text(self, now: datetime) -> str:
        return f"No sign of life from the Agent Hub since {self._clock(now, now)}. The Mini, its internet or the hub is down."

    def _pause_text(self, until: datetime, now: datetime) -> str:
        return f"The Agent Hub is not back. The planned pause ended {self._clock(until, now)}."

    def _fault_text(self, late: list[alive.Part], now: datetime) -> str:
        first, more = late[0], len(late) - 1
        since = self._clock(first.at, now)
        if first.disk_full:  # a restart would not help, and he can do something
            # what is only late goes on once there is room; what ended does not
            gone = ", ".join(p.name for p in late if p.ended)
            return (
                f"The Agent Hub runs, but its disk is nearly full (under 2 GB free, since about {since}): new messages may not be "
                "saved. Free some space on the Mini"
                + (f". Stopped as well: {gone}." if gone else "; it goes on by itself.")
            )
        also = f" and {more} more" if more else ""
        return (
            f"The Agent Hub runs, but not all of it works. Stopped: {first.name}{also}, "
            f"since about {since}."
        )

    def _status(self, st: State, now: datetime) -> str:
        """scripts/heartbeat.sh goes by the start of it: "off-site alarm" = this one will tell him of a dead hub (or is paused, or
        has told him), so the heartbeat does not ring for the same fault."""
        due, pause = _at(st.due), _at(st.pause)
        if pause is not None:
            held = "" if self._covers(st, pause) else " (not confirmed by the push service yet)"
            return f"off-site alarm paused until {self._clock(pause, now)}{held}"
        if st.rang is not None:
            return "off-site alarm: rang, no all-clear yet"
        if due is None:
            why = (
                f"the push service refuses ({st.refused})"
                if st.refused
                else "the push service has not confirmed it"
            )
            return f"no off-site alarm: {why}"
        if due - now > AHEAD + timedelta(minutes=1):  # held beyond midnight UTC (_move)
            return f"no off-site alarm for now: the day's messages are used up, the next one rings at {self._clock(due, now)}"
        return f"off-site alarm on: rings at {self._clock(due, now)} unless the hub moves it"

    def _say(self, text: str) -> None:
        self.says = text
        kind = text.partition(":")[0]
        if kind != self._logged:  # at the start, and whenever that changes
            self._logged = kind
            (log.warning if kind.startswith("no ") else log.info)(text)

    async def _line(self, text: str, rang: datetime, now: datetime) -> None:
        """In his DM, as already pushed: the wake dispatcher does not ring for it too."""
        try:
            async with asyncio.timeout(SAVE_S), self.db.write() as c:
                seq = await system_posts.dispatch_owner(
                    c,
                    text,
                    {"alert": "hub_alive"},
                    cls=attention.INTERRUPT,
                    subject=f"alive:{_iso(rang)}",
                    pushed_at=attention._iso(rang),  # noqa: SLF001
                    source=attention.HUB,
                    at=attention._iso(now),  # noqa: SLF001
                )
        except Exception as e:  # noqa: BLE001  he has the push; the line is for later reading
            log.warning("off-site alarm: no line on the hub (%s)", type(e).__name__)
            return
        if attention.ON:  # without it the dispatcher rings for every line it hears of
            await system_posts.published(self.notifier, system_posts.OWNER_ROOM, seq)

    # ---- its row ---------------------------------------------------------------------------------
    async def _load(self) -> State:
        if self.st is None:
            row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY,))
            kept = json.loads(row["value"]) if row and row["value"] else {}
            self.st = State(**{k: v for k, v in kept.items() if k in State.__dataclass_fields__})
        return self.st

    async def _save(self, now: datetime) -> bool:
        assert self.st is not None
        try:
            async with asyncio.timeout(SAVE_S), self.db.write() as c:
                await c.execute(
                    "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'deadman')"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (KEY, json.dumps(asdict(self.st)), _iso(now)),
                )
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("off-site alarm: its state could not be stored (%s)", type(e).__name__)
            return False


# ---- his switch for planned work ---------------------------------------------------------------------
router = APIRouter(prefix="/v1/deadman", tags=["deadman"])


class Pause(BaseModel):
    hours: float = Field(ge=0, le=MAX_PAUSE_H)


def _his(ctx: AuthContext) -> None:
    if not (cm.is_owner(ctx) or cm.is_admin(ctx)):
        raise HubError(403, "only the owner or an admin")


@router.get("")
async def get_state(request: Request, ctx: AuthContext = Depends(current_agent)) -> dict[str, Any]:
    _his(ctx)
    d: DeadMan = request.app.state.deadman
    return {"alarm": d.says, "paused_until": d.st.pause if d.st else None}


@router.put("/pause")
async def put_pause(
    body: Pause,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _his(ctx)
    d: DeadMan = request.app.state.deadman
    out = await d.pause(body.hours, d.clock())
    async with db.write() as c:
        await audit(
            c, ctx.agent_id, "deadman.pause", None, {"hours": body.hours, "held": out["held"]}
        )
    return out

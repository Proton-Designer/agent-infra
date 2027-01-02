"""TASK-244 (Comms v2 §7.5): one place decides whether something interrupts Ayman. Off unless HUB_ATTENTION=1; off = every path
behaves as before.

Every item has a CLASS given by the code path that raises it (a constant in the hub, never read from a message):
  interrupt                          a push
  decision, question                 a push with a deadline, or when it waits on him right now (a task in input_required, a
                                     permission prompt)
  anything else                      no push: it is in its room and in the digest
A push is further held back by, in this order: the same event (one push, `_event` says what counts as the same: what the hub
itself knows about the card, prompt or machine, else the same subject within 60 minutes, whose line counts repeats); quiet
hours (queued, then ONE push when they end, for what is still true by then (`_over`); a question whose deadline falls inside them
still pushes); and the daily budget (then it is listed as held in the digest). The hub-down alarm (TASK-238) rings from outside the hub, in quiet hours too (a dead hub cannot dispatch); the hub records
it afterwards, and it counts against that day's budget.

The push itself is still the hub's one channel to him, his wake setting (the wake dispatcher). With none configured, items are
only recorded. No model, no content in any push."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from hub import alive
from hub.agents.label import owner_label
from hub.db.audit import audit
from hub.db.conn import Database

log = logging.getLogger("hub.attention")

INTERRUPT, DECISION, QUESTION, REPORT, ACTIVITY = (
    "interrupt",
    "decision",
    "question",
    "report",
    "activity",
)
DEDUPE_S = 3600
LASTS_S = 7 * 86400  # an event that goes on this long may ring once more
# `source` of the hub's own alarms (public exposure, a broken bridge, hub down): their own reserve. They ring always (deduped),
# in quiet hours too, and never use up or wait for the daily budget. No agent id can contain "@".
HUB = "@hub"
# only an interrupt of the hub's own is outside the day's budget: anything else it raises is counted like the rest. So is a long queue
# wait, which is told once in its life: it neither uses up a push nor waits for one (his quiet hours it does wait for)
ONCE = "queue-wait:"
_BUDGETED = f"(IFNULL(source, '') != '@hub' OR cls != 'interrupt') AND substr(subject_key, 1, {len(ONCE)}) != '{ONCE}'"
RELEASE_LABEL = "held overnight"
PROMPT_AFTER_S = 30  # the terminal shows a permission prompt within this many seconds after the question on his phone ended

# NIGHT-4 (item 27): how loud each thing is, by the path that raises it (the head of its subject key). A test fails for a path
# that is not here. Only `now` may push; a level never makes anything ring that did not ring before.
#   now       work stands still and only he can end it, or something that affects him is broken
#   today     needs him, other work goes on: Needs you, no push
#   whenever  no push ever; folded on Home
#   record    nobody has to do anything: the digest and Activity
LEVEL_WORDS = {
    "now": "Rings your phone, after quiet hours. These ring at any hour: trouble with the hub or the Mini, a critical reminder or "
    "mail, and a new message of yours that its agent has not read (a task from your scratch pad counts as one).",
    "today": "In Needs you. No ring.",
    "whenever": "In Needs you under When you have time. Never rings.",
    "record": "Nothing for you to do: the digest and Activity.",
}
LEVELS = {
    "hubdown": "now", "said": "now", "alive": "now", "permission": "now", "item": "now",
    "oauth_auto_approve": "now", "revoked": "now", "slack_peer_changed": "now",  # who got in: as loud as before
    "needs-you": "today",  # the blocker pass says more, when there is one
    "input": "today", "ask": "today", "stuck": "today", "unread": "today", "silent": "today", "machine": "today",
    "overload": "today", "oauth-disconnected": "today", "directive": "today", "gate-repair": "today", "codex-auth": "today",
    "service": "today", "ops": "today", "report": "today", "owner_view_lost": "today", "chatname": "today",
    "pad-waits": "today",  # IDEA-CHAIN: a pad card nobody picked up
    "quota": "record", "queue-wait": "record", "unread-clear": "record", "reply": "record", "gate-admission": "record",
    "brain": "record", "daily_digest": "record", "doorbell_failed": "record", "doorbell_lapsed": "record",
    "hop_limit": "record", "pair_limit": "record", "msg": "record",
    # raised with no subject of their own, so the alert's name is the subject
    "hub_alive": "now", "hub_down": "now", "hub_quiet": "now", "permission_wait": "now", "oauth-replay": "now", "clock-jump": "now",
    "chat_name": "today", "codex_auth": "today", "gate_repair": "today", "item_answer": "today", "item_turn": "today", "ladder_stuck": "today",
    "machine_overload": "today", "oauth-expiring": "today", "oauth-ran-out": "today", "owner_ask": "today",
    "token-rotation": "today", "unreachable": "today", "unread_alarm": "today", "unread_silent": "today",
    "board_reply": "record", "gate_admission": "record", "item_withdrawn": "record", "librarian-pass-due": "record",
    "queue_wait": "record", "quota_hold": "record", "rules_changed": "record", "unread_cleared": "record",
}  # fmt: skip
MODES = ("off", "shadow", "on")
MODE_KEY = "alert_levels_mode"
LEVEL_DEFAULT = (
    "shadow"  # set from HUB_ALERT_LEVELS when the hub starts; the switch in Settings wins
)
PASS_WAIT_S = 600  # a wait on him this young with no pass yet: its push holds for the pass
RECHECK_S = 120

# NIGHT-18: a DM that only answers him ("Yes, I got it.") is not something for him to answer. Told by what the message is, and narrowly:
# a reply in the thread of his message or said within minutes of it, one short paragraph, no question, and none of the words by which anything is asked of him or said to
# be stuck. Anything else stays in Needs you: when unsure, it is a question.
ANSWER_S = 900
ANSWER_MAX = 250
_ASKS = re.compile(
    r"\?|\b(?:you|your|yours|please|me|need\w*|block\w*|stuck|wait\w*|confirm\w*|approv\w*|reply|decide|choose|yes or no|cannot|unable|"
    r"can['’]t|couldn['’]t|fail\w*|error\w*|stopped|refus\w*)\b",
    re.I,
)


def only_answers(
    body: str, requires_ack: bool, asked_at: str | None, said_at: str, in_his_thread: bool = False
) -> bool:
    """`asked_at`: his newest message in that chat before this one. `in_his_thread`: it is a reply to a message of his."""
    text = (body or "").strip()
    if requires_ack or not text or "\n" in text or len(text) > ANSWER_MAX or _ASKS.search(text):
        return False
    soon = bool(asked_at) and (_t(said_at) - _t(str(asked_at))).total_seconds() <= ANSWER_S
    return in_his_thread or soon


ON = False
BUDGET = 8
PER_SOURCE = 2  # pushes a day that any one agent can cause; the rest are held for the digest
QUIET = ("23:00", "07:00")
TZ = "America/Chicago"


def configure(on: bool, budget: int, quiet: str, tz: str, per_source: int = 2) -> None:
    global ON, BUDGET, QUIET, TZ, PER_SOURCE
    start, _, end = quiet.partition("-")
    for t in (start, end):  # a typo stops the start, loudly
        datetime.strptime(t, "%H:%M")
    ZoneInfo(tz)
    ON, BUDGET, QUIET, TZ, PER_SOURCE = on, budget, (start, end), tz, per_source


async def level_mode(db: Database) -> str:
    """off | shadow (nothing changes, Settings shows what would) | on. The switch in Settings, else HUB_ALERT_LEVELS."""
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
    return row["value"] if row and row["value"] in MODES else LEVEL_DEFAULT


async def level_of(db: Database, subject: str, now: datetime) -> str | None:
    """How loud this one is. None: not known yet (a wait on him whose pass is still to come, or that an agent is trying)."""
    head, _, rest = subject.partition(":")
    if head == "needs-you":
        b = await db.fetchone(
            "SELECT b.created_at, p.level, p.state FROM task_blockers b LEFT JOIN blocker_passes p ON p.blocker_id=b.id"
            " WHERE b.task_id=? AND b.on_kind='owner' AND b.resolved_at IS NULL",
            (rest,),
        )
        if b and b["state"] == "trying":
            return None
        if b and b["level"]:
            return b["level"]
        read = await db.fetchone(
            "SELECT 1 FROM hub_state WHERE key='blocker_pass_mode' AND value='off'"
        )
        if b and not read and now - _t(b["created_at"]) < timedelta(seconds=PASS_WAIT_S):
            return None
    return LEVELS.get(head, "today")


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def quiet_until(now: datetime) -> datetime | None:
    """When the quiet hours we are in end, or None outside them."""
    start, end = QUIET
    if start == end:
        return None
    local = now.astimezone(ZoneInfo(TZ))
    at = local.strftime("%H:%M")
    inside = start <= at < end if start < end else (at >= start or at < end)
    if not inside:
        return None
    h, m = map(int, end.split(":"))
    over = local.replace(hour=h, minute=m, second=0, microsecond=0)
    return (over if over > local else over + timedelta(days=1)).astimezone(UTC)


def day_start(now: datetime) -> str:
    local = now.astimezone(ZoneInfo(TZ))
    return _iso(local.replace(hour=0, minute=0, second=0, microsecond=0))


async def record(
    c: Any,
    seq: int,
    cls: str,
    subject_key: str,
    deadline: str | None,
    at: str,
    *,
    ring: bool = False,
    pushed_at: str | None = None,
    source: str
    | None = None,  # the agent whose action raised it (None = the hub itself): its share of the day is limited
) -> None:
    """Inside the transaction that stores the message the item is about. The first class given to a message stands."""
    await c.execute(
        "INSERT OR IGNORE INTO attention_items(seq, cls, subject_key, deadline, created_at, ring, state, judged_at,"
        " pushed_at, source) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            seq,
            cls,
            subject_key[:200],
            deadline,
            at,
            int(ring),
            "pushed" if pushed_at else "new",
            pushed_at,
            pushed_at,
            source,
        ),
    )


async def allow(
    db: Database,
    seq: int,
    cls: str,
    subject_key: str,
    now: datetime | None = None,
    *,
    ring: bool = False,
    source: str | None = None,
) -> bool:
    """The wake dispatcher's one question before it rings Ayman for message `seq`. A message the hub did not class when it
    stored it gets `cls`, which the dispatcher chose from its own code path."""
    now = now or datetime.now(UTC)
    async with db.write() as c:
        await record(c, seq, cls, subject_key, None, _iso(now), ring=ring, source=source)
    return await judge(db, seq, now)


_HEARTBEAT = re.compile(r"^(\d{9,11}) (hub and brain|hub|brain)$")
# a sentence some program left for the heartbeat to send (run/say/<name>.txt), whatever its name
_SAID = re.compile(r"^(\d{9,11}) say:([\w.-]{1,60}) (.{1,500})$")
# the hub itself or its database: the hub's own reserve, like "hub is down". Every other sentence is a push of the day's budget
_SAID_RESERVE = frozenset({"database", "keeper-hub"})
# one the heartbeat handed over instead of sending it (heartbeat/tell/<time>.<name>, beside `alerts`): it has not rung
_HANDED = re.compile(r"^(\d{9,11})\.([\w.-]{1,60})$")


async def collect(
    db: Database, notifier: Any, now: datetime | None = None, alerts: Path | None = None
) -> int:
    """Raise, once each, what no code path posts by itself: a permission prompt left waiting (232), a message unread at the
    end of the wake ladder (234), requests held for a usage window (237), and the hub-down alarm that rang him while the hub
    could not (238: `alerts` is the file heartbeat.sh writes; it already rang, so it is only recorded and counted), and the
    sentences it passed on for other programs."""
    from hub.agents import personas_requests
    from hub.delivery import hook_presence, ladder, quota, unread
    from hub.messages import system_posts

    now = now or datetime.now(UTC)
    found: list[dict[str, Any]] = []
    for agent, since in await hook_presence.long_waits(db):
        found.append(
            dict(
                subject=f"permission:{agent}:{since}",
                cls=QUESTION,
                ring=True,  # it waits on him now
                source=agent,
                text=f"{await _name(db, agent)} waits on a permission prompt since {hook_presence.local_hhmm(since)}.",
                data={"alert": "permission_wait", "agent": agent},
            )
        )
    for r in await personas_requests.waiting(db) if personas_requests.on() else []:
        found.append(  # CHAT-NAMES: once per request, kept for the morning in quiet hours like any question
            dict(
                subject=f"chatname:{r['id']}",
                cls=QUESTION,
                text=f"A chat on {r['door_label']} asks for the name {r['name']}. Yes or no is on Home; if you do nothing it gets no name.",
                data={"alert": "chat_name", "request": r["id"]},
            )
        )
    silent = await unread.outages(db)  # already told by the unread alarm: one alert per outage
    for s in await ladder.stuck(db):
        if silent.get(s["agent_id"], {}).get("alerted"):
            continue
        found.append(
            dict(
                subject=f"stuck:{s['agent_id']}:{s['sender_id']}:{s['since']}",
                cls=INTERRUPT,
                source=s["sender_id"] if s["sender_id"] not in ("system", "ayman") else None,
                text=f"{await _name(db, s['agent_id'])} has not read {s['n']} message(s) from "
                f"{await _name(db, s['sender_id'])}.",
                data={"alert": "ladder_stuck", "agent": s["agent_id"]},
            )
        )
    for h in await db.fetchall(
        "SELECT agent_id, release_at, COUNT(*) AS n FROM quota_holds WHERE released_at IS NULL"
        " GROUP BY agent_id, release_at"
    ):
        found.append(
            dict(
                subject=f"quota:{h['agent_id']}:{h['release_at']}",
                cls=REPORT,
                text=f"{await _name(db, h['agent_id'])} is near its usage limit: {h['n']} request(s) held until "
                f"{quota.hhmm(h['release_at'])}.",
                data={"alert": "quota_hold", "agent": h["agent_id"]},
            )
        )
    for line in (await asyncio.to_thread(_read, alerts))[-20:] if alerts else []:
        said = _SAID.match(line)
        if said and now.timestamp() - int(said.group(1)) < 2 * 86400:
            name = said.group(2)
            found.append(
                dict(
                    subject=f"said:{said.group(1)}:{name}",
                    cls=INTERRUPT,
                    source=HUB if name in _SAID_RESERVE else None,
                    pushed_at=_iso(datetime.fromtimestamp(int(said.group(1)), UTC)),
                    text=said.group(3).strip(),
                    data={"alert": "said", "name": name},
                )
            )
        m = _HEARTBEAT.match(line)
        if m and now.timestamp() - int(m.group(1)) < 2 * 86400:
            rang = datetime.fromtimestamp(int(m.group(1)), UTC)
            found.append(
                dict(
                    subject=f"hubdown:{m.group(1)}",
                    cls=INTERRUPT,
                    source=HUB,
                    pushed_at=_iso(rang),
                    text=f"The {m.group(2)} on the Mac Mini was down at {rang.astimezone(ZoneInfo(TZ)):%H:%M} "
                    "(the heartbeat alarm rang you directly).",
                    data={"alert": "hub_down"},
                )
            )
    handed = await asyncio.to_thread(_handed, alerts.parent / "tell") if alerts else []
    for _, at, name, text in handed:
        found.append(
            dict(
                subject=f"said:{at}:{name}",  # as if it had been sent: whichever way it goes, it is raised once
                cls=INTERRUPT,
                text=text,
                data={"alert": "said", "name": name},
            )
        )
    raised = 0
    for item in found:

        async def new(_c: Any, subject: str = item["subject"][:200]) -> bool:
            return not await db.fetchone(
                "SELECT 1 FROM attention_items WHERE subject_key=?", (subject,)
            )

        if not await new(None):
            continue
        text, data = item.pop("text"), item.pop("data")
        if await system_posts.notify_owner(db, notifier, text, data, **item, first=new):
            raised += 1
    for (
        path,
        at,
        name,
        _,
    ) in handed:  # only what is stored: a file left there is sent by the heartbeat after 15 minutes
        if await db.fetchone(
            "SELECT 1 FROM attention_items WHERE subject_key=?", (f"said:{at}:{name}",)
        ):
            with contextlib.suppress(OSError):
                await asyncio.to_thread(path.unlink, missing_ok=True)
    return raised


def _handed(folder: Path) -> list[tuple[Path, str, str, str]]:
    out = []
    try:
        for path in sorted(folder.expanduser().iterdir())[:50]:
            if m := _HANDED.match(path.name):
                if text := " ".join(path.read_text(errors="replace")[:500].split()):
                    out.append((path, m.group(1), m.group(2), text))
    except OSError:
        pass  # no folder, or one file that went away: the next look
    return out


def _read(path: Path) -> list[str]:
    try:
        return (
            path.expanduser().read_text(errors="replace").splitlines()
        )  # a sentence may be cut inside a character
    except OSError:
        return []


async def _name(db: Database, agent_id: str) -> str:
    r = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,))
    return owner_label(agent_id, r["display_name"] if r else None)


async def loop(db: Database, notifier: Any, alerts: Path | None, every_s: float = 30.0) -> None:
    while True:
        try:
            await collect(db, notifier, alerts=alerts)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("attention sweep failed")
        await asyncio.sleep(every_s)


async def pushes_today(db: Database, now: datetime | None = None) -> int:
    row = await db.fetchone(
        f"SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE pushed_at >= ? AND {_BUDGETED}",  # noqa: S608
        (day_start(now or datetime.now(UTC)),),
    )
    return int(row["n"]) if row else 0


def _card(subject: str) -> str:
    """The card a line is about: `needs-you:<card>` (the blocker), `input:<agent>:<card>` (the card's own state line) and
    `ask:<question>:<card>` (a question asked about it)."""
    head, _, rest = subject.partition(":")
    if head == "needs-you":
        return rest
    return rest.rpartition(":")[2] if head in ("input", "ask") and ":" in rest else ""


def unread_agent(subject: str) -> str:
    """The agent that `unread:<agent>:...` / `stuck:<agent>:...` says is not reading."""
    head, _, rest = subject.partition(":")
    return rest.partition(":")[0] if head in ("unread", "stuck") else ""


async def _waits(db: Database, card: str) -> tuple[int, int] | None:
    """From the card's own history: (the last message before what it waits for now, the same but an earlier wait in the very same
    words counts as this one). None when the hub has no such history."""
    waits: list[tuple[int, Any]] = []
    before, waiting = 0, False
    for u in await db.fetchall(
        "SELECT seq, json_extract(data,'$.state') AS state, json_extract(data,'$.note') AS note FROM messages"
        " WHERE thread_root = COALESCE((SELECT thread_root FROM messages WHERE id=:card), :card) AND kind='task_update'"
        " AND json_extract(data,'$.task')=:card ORDER BY seq",
        {"card": card},
    ):
        if u["state"] != "input_required":
            before, waiting = u["seq"], False
        elif not waiting:
            waits.append((before, u["note"]))
            waiting = True
    if not waits:
        return None
    first = waits[-1]
    for w in reversed(waits):
        if w[1] != first[1]:
            break
        first = w
    return waits[-1][0], first[0]


async def _event(db: Database, item: Any, hour: str) -> Callable[[Any], bool]:
    """Is an earlier line about the same event as `item`? `hour` = one hour before now."""
    key, head = item["subject_key"], item["subject_key"].partition(":")[0]

    def recent(r: Any) -> bool:
        return r["judged_at"] > hour

    if card := _card(key):
        # with no history on the hub only the hour decides
        now_from, words_from = await _waits(db, card) or (item["seq"], 0)
        open_asks = {
            r["id"]
            for r in await db.fetchall("SELECT id FROM owner_asks WHERE answered_at IS NULL")
        }
        if head == "ask":
            # it may repeat what the card said; a second question about the card is news
            last = await db.fetchone(
                "SELECT MAX(seq) AS seq FROM attention_items WHERE substr(subject_key,1,4)='ask:'"
                " AND substr(subject_key,-?)=? AND seq < ?",
                (len(card) + 1, f":{card}", item["seq"]),
            )
            now_from = max(now_from, (last and last["seq"]) or 0)
            words_from = max(words_from, now_from)

        def same_card(r: Any) -> bool:
            if _card(r["subject_key"]) != card:
                return False
            if r["subject_key"].startswith("ask:"):
                return head != "ask" and recent(r) and r["subject_key"].split(":")[1] in open_asks
            return r["seq"] > now_from or (recent(r) and r["seq"] > words_from)

        return same_card
    if head == "permission":  # asked on his phone first, then shown at the terminal: one prompt
        _, agent, since = key.split(":", 2)
        asked = {
            f"ask:{r['id']}"
            for r in await db.fetchall(
                "SELECT id FROM owner_asks WHERE asker_id=? AND reply_message_id='hook'"
                " AND (answer IS NULL OR answer=default_option) AND COALESCE(answered_at, deadline) >= ?",
                (agent, _iso(_t(since) - timedelta(seconds=PROMPT_AFTER_S))),
            )
        }
        return lambda r: r["subject_key"] == key or r["subject_key"] in asked
    if agent := unread_agent(key):
        from hub.machines import service as machines

        if host := await machines.away(db, agent):  # one machine is away, not each agent on it
            there = {
                r["id"]
                for r in await db.fetchall("SELECT id FROM agents WHERE machine=?", (host["host"],))
            }
            return lambda r: (
                r["created_at"] >= host["since"]
                and (
                    r["subject_key"] == f"machine:{host['host']}"
                    or unread_agent(r["subject_key"]) in there
                )
            )
        if head == "stuck":  # one agent that does not read, whoever wrote to it
            return lambda r: recent(r) and r["subject_key"].startswith(f"stuck:{agent}:")
    return lambda r: recent(r) and r["subject_key"] == key


async def _told(
    db: Database, item: Any, now: datetime, states: tuple[str, ...], flaps: bool = True
) -> Any:
    """The other line that already told him of this event, or None. `flaps`: an alarm that comes and goes is one alarm until it has
    been quiet for an hour, so its repeats count too."""
    if flaps and item["subject_key"].partition(":")[0] in ("machine", "service", "overload"):
        states = (*states, "repeat")
    same = await _event(db, item, _iso(now - timedelta(seconds=DEDUPE_S)))
    for r in await db.fetchall(
        "SELECT seq, subject_key, judged_at, created_at FROM attention_items"  # noqa: S608 (fixed text)
        f" WHERE seq != ? AND judged_at > ? AND state IN ({','.join('?' * len(states))}) ORDER BY seq",
        (item["seq"], _iso(now - timedelta(seconds=LASTS_S)), *states),
    ):
        if same(r):
            return r
    return None


async def judge(db: Database, seq: int, now: datetime | None = None) -> bool:
    """Push now for the item of message `seq`? Decided once; asked again it is always no."""
    now = now or datetime.now(UTC)
    stamp = _iso(now)
    async with db.write() as c:
        async with c.execute(
            "SELECT * FROM attention_items WHERE seq=? AND state='new'", (seq,)
        ) as cur:
            item = await cur.fetchone()
        if item is None:
            return False

        async def decided(state: str, **more: str) -> None:
            cols = "".join(f", {k}=?" for k in more)  # fixed column names from this module
            await c.execute(
                f"UPDATE attention_items SET state=?, judged_at=?{cols} WHERE seq=?",  # noqa: S608
                (state, stamp, *more.values(), seq),
            )

        cls, deadline = item["cls"], item["deadline"]
        if not (cls == INTERRUPT or (cls in (DECISION, QUESTION) and (deadline or item["ring"]))):
            await decided("digest")
            return False
        until = quiet_until(now)
        levels = await level_mode(db) == "on"
        # what may ring right now is not told by a line that still waits for the morning; with levels on, only
        # the hub's own interrupts ring at night (a real outage, a critical reminder, a fresh unread message of his)
        at_night = (
            not levels
            and until is not None
            and cls == QUESTION
            and deadline
            and _t(deadline) <= until
        )
        loud = (item["source"] == HUB and cls == INTERRUPT) or at_night
        first = await _told(db, item, now, ("pushed",) if loud else ("pushed", "queued"))
        if first is not None:
            await decided("repeat")
            # "again" is said of the same notice coming back, not of the other wording of one event
            if first["subject_key"] == item["subject_key"]:
                await _count_repeat(c, first["seq"])
            return False
        if item["source"] == HUB and cls == INTERRUPT:  # a real outage: rings in quiet hours too
            await decided("pushed", pushed_at=stamp)
            return True
        if levels:
            level = await level_of(db, item["subject_key"], now)
            if level is None:  # `release` asks again
                await decided("queued", due_at=_iso(until or now + timedelta(seconds=RECHECK_S)))
                return False
            if level != "now":
                await decided("digest")
                return False
        if until is not None and not at_night:
            await decided("queued", due_at=_iso(until))
            return False
        if item["source"] not in (
            None,
            HUB,
        ):  # one agent cannot spend the day: its share, then the digest
            async with c.execute(
                "SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE source=? AND pushed_at >= ?",
                (item["source"], day_start(now)),
            ) as cur:
                mine = await cur.fetchone()
            assert mine is not None  # an aggregate always returns a row
            if mine["n"] >= PER_SOURCE:
                await decided("held")
                return False
        async with c.execute(
            f"SELECT COUNT(DISTINCT pushed_at) AS n FROM attention_items WHERE pushed_at >= ? AND {_BUDGETED}",  # noqa: S608
            (day_start(now),),
        ) as cur:
            counted = await cur.fetchone()
        assert counted is not None  # an aggregate always returns a row
        if counted["n"] >= BUDGET and not item["subject_key"].startswith(ONCE):
            await decided("held")
            return False
        await decided("pushed", pushed_at=stamp)
        return True


async def _count_repeat(c: Any, seq: int) -> None:
    """The counter on the line. Only on the hub's own lines: nobody else's words are ever changed."""
    await c.execute("UPDATE attention_items SET repeats = repeats + 1 WHERE seq=?", (seq,))
    async with c.execute("SELECT repeats FROM attention_items WHERE seq=?", (seq,)) as cur:
        got = await cur.fetchone()
    assert got is not None  # updated just above
    n = got["repeats"]
    async with c.execute(
        "SELECT body FROM messages WHERE seq=? AND sender_id='system'", (seq,)
    ) as cur:
        row = await cur.fetchone()
    if row is not None:
        base = row["body"].split("\n(again ")[0]
        await c.execute(
            "UPDATE messages SET body=? WHERE seq=?", (f"{base}\n(again {n} more time(s))", seq)
        )


async def put_off(db: Database, seqs: list[int], now: datetime) -> bool:
    """A push that was allowed but not sent yet is looked at again right before it goes. In quiet hours, unless it carries a
    hub alarm or a question whose deadline falls inside them, its items join the queue for the ONE push at their end (which
    asks the daily budget again). True = do not send now."""
    until = quiet_until(now)
    if until is None or not seqs:
        return until is not None
    marks = ",".join("?" * len(seqs))
    async with db.write() as c:
        rows = await db.fetchall(
            f"SELECT seq, cls, deadline, source FROM attention_items WHERE state='pushed' AND seq IN ({marks})",  # noqa: S608
            tuple(seqs),
        )
        for r in rows:
            if (r["source"] == HUB and r["cls"] == INTERRUPT) or (
                r["cls"] == QUESTION and r["deadline"] and quiet_until(_t(r["deadline"])) == until
            ):
                return False
        for r in rows:
            await c.execute(
                "UPDATE attention_items SET state='queued', pushed_at=NULL, judged_at=?, due_at=? WHERE seq=?",
                (_iso(now), _iso(until), r["seq"]),
            )
    return True


async def queued_due(db: Database, now: datetime) -> list[int]:
    """The messages the next `release` at `now` covers: its ring carries them, so one held up can queue them again."""
    rows = await db.fetchall(
        "SELECT seq FROM attention_items WHERE state='queued' AND due_at <= :now OR state='repeat' AND seq >"
        " (SELECT MIN(seq) FROM attention_items WHERE state='queued' AND due_at <= :now) ORDER BY seq",
        {"now": _iso(now)},
    )
    return [r["seq"] for r in rows]


async def _over(db: Database, item: Any, now: datetime) -> bool:
    """Has what this line asks of him ended, by the hub's own records? Unknown = no."""
    from hub.delivery import ladder, reminders, unread  # lazy: the delivery modules read this one

    if await db.fetchone(
        f"SELECT 1 FROM messages m WHERE m.seq=? AND {reminders.OUT_OF_DATE}",
        (item["seq"],),  # noqa: S608 (fixed text)
    ):
        return True
    key = item["subject_key"]
    head, _, rest = key.partition(":")
    if head == "ask":
        q = await db.fetchone(
            "SELECT answered_at, deadline FROM owner_asks WHERE id=?", (rest.partition(":")[0],)
        )
        return q is not None and (q["answered_at"] is not None or q["deadline"] <= _iso(now))
    if head == "brain" and rest.startswith(("auth_expired:", "polling_failed:")):
        return not await db.fetchone(  # the indexer has reported that it polls again
            "SELECT 1 FROM messages WHERE seq=? AND json_extract(data,'$.open')=1", (item["seq"],)
        )
    if card := _card(key):
        t = await db.fetchone(
            f"SELECT {reminders.CARD_ASKS} AS waits FROM tasks t WHERE t.message_id=?",
            (card,),  # noqa: S608 (fixed text)
        )
        if t is None:
            return False
        waits = await _waits(db, card)
        return not t["waits"] or (waits is not None and item["seq"] <= waits[1])
    if head == "permission":
        agent, _, since = rest.partition(":")
        return not await db.fetchone(
            "SELECT 1 FROM agent_beacons WHERE agent_id=? AND state='blocked_permission' AND since=?",
            (agent, since),
        )
    if agent := unread_agent(key):
        if head == "unread":
            return agent not in await unread.outages(db)
        return agent not in {s["agent_id"] for s in await ladder.stuck(db, now)}
    if head == "service":
        host, _, names = rest.partition(":")
        marks = [
            await db.fetchone("SELECT 1 FROM hub_state WHERE key=?", (f"service_down:{host}:{n}",))
            for n in names.split(",")
        ]
        return not any(marks)
    if head == "overload":
        m = await db.fetchone(
            "SELECT json_extract(metrics,'$.alert') AS alert FROM machines WHERE host=?", (rest,)
        )
        return m is not None and not m["alert"]
    if head == "queue-wait":  # the machine's last report carries no wait that he was told of
        m = await db.fetchone(
            "SELECT json_extract(metrics,'$.queue_told.owner') AS told FROM machines WHERE host=?",
            (rest,),
        )
        return m is not None and not m["told"]
    if (
        head == "oauth-disconnected"
    ):  # `rest` = the sign-in that ended; its agent has another by now
        return bool(
            await db.fetchone(
                "SELECT 1 FROM oauth_refresh WHERE agent_id IN (SELECT agent_id FROM oauth_refresh WHERE family=?)"
                " AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ?",
                (rest, _iso(now)),
            )
        )
    if head == "directive":
        return not await db.fetchone(
            "SELECT 1 FROM goal_deliveries WHERE goal_id=? AND escalated_at IS NOT NULL AND acked_at IS NULL"
            " AND superseded=0",
            (rest,),
        )
    return False


async def release(db: Database, now: datetime | None = None) -> bool:
    """Quiet hours are over: everything queued that is still true becomes ONE push (or is listed as held when the budget is
    spent). What ended meanwhile, or rang meanwhile by another line, stays in the digest."""
    now = now or datetime.now(UTC)
    stamp = _iso(now)
    if quiet_until(now) is not None:
        return False
    # asked on every tick: no write turn when nothing waits
    if not await db.fetchone(
        "SELECT 1 FROM attention_items WHERE state='queued' AND due_at <= ?", (stamp,)
    ):
        return False
    async with db.write() as c:
        due = await db.fetchall(
            "SELECT * FROM attention_items WHERE state='queued' AND due_at <= ? ORDER BY seq",
            (stamp,),
        )
        open_, dropped = [], set()
        levels = await level_mode(db) == "on"
        for r in list(due):
            if levels and not (r["source"] == HUB and r["cls"] == INTERRUPT):
                level = await level_of(db, r["subject_key"], now)
                if level is None:
                    await c.execute(
                        "UPDATE attention_items SET due_at=? WHERE seq=?",
                        (_iso(now + timedelta(seconds=RECHECK_S)), r["seq"]),
                    )
                    continue
                if level != "now":
                    dropped.add(r["seq"])
                    continue
            if await _over(db, r, now) or await _told(
                db, r, _t(r["judged_at"]), ("pushed",), flaps=False
            ):
                dropped.add(r["seq"])
            else:
                open_.append(r["seq"])
        # a line that was only a repeat of one that ended, about something that has not, takes its place
        for r in await db.fetchall(
            "SELECT * FROM attention_items WHERE state='repeat' AND seq > ? ORDER BY seq",
            (min(dropped, default=2**62),),
        ):
            first = await _told(db, r, _t(r["judged_at"]), ("pushed", "queued"))
            if (first is None or first["seq"] in dropped) and not await _over(db, r, now):
                open_.append(r["seq"])
        once = any(r["seq"] in open_ and r["subject_key"].startswith(ONCE) for r in due)
        spent = (
            await pushes_today(db, now) >= BUDGET and not once
        )  # that push goes anyway: the rest rides along
        for seqs, state, pushed_at in (
            (dropped, "digest", None),
            (open_, "held" if spent else "pushed", None if spent else stamp),
        ):
            for seq in seqs:
                await c.execute(
                    "UPDATE attention_items SET state=?, pushed_at=?, judged_at=? WHERE seq=?",
                    (state, pushed_at, stamp, seq),
                )
    return bool(open_) and not spent


async def held_today(db: Database, now: datetime | None = None) -> int:
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM attention_items WHERE state='held' AND judged_at >= ?",
        (day_start(now or datetime.now(UTC)),),
    )
    return int(row["n"]) if row else 0


async def status(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """Counts only, for Home."""
    now = now or datetime.now(UTC)
    return {
        "pushes": await pushes_today(db, now),
        "budget": BUDGET,
        "quiet": quiet_until(now) is not None,
        "held": await held_today(db, now),
    }


async def recent(db: Database, limit: int = 20) -> list[dict[str, Any]]:
    """For Settings: the last alerts, how loud each is by the table, and what became of it. No message words."""
    now = datetime.now(UTC)
    rows = await db.fetchall(
        "SELECT subject_key, cls, state, created_at, pushed_at, repeats FROM attention_items ORDER BY seq DESC LIMIT ?",
        (limit,),
    )
    return [
        dict(r) | {
            "what": r["subject_key"].partition(":")[0].replace("_", " ").replace("-", " "),
            "level": await level_of(db, r["subject_key"], now) or "waiting",
        }
        for r in rows
    ]  # fmt: skip


async def set_level_mode(db: Database, to: str, actor: str, now: datetime) -> None:
    if to not in MODES:
        raise ValueError(f"one of {MODES}")
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (MODE_KEY, to, _iso(now)),
        )
        await audit(c, actor, "alert_levels.mode", None, {"to": to})

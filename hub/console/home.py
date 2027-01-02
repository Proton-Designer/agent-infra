"""Home briefing (TASK-171, server half): the Needs-you AGGREGATOR and the deterministic briefing text. Contract: wip/contract-171.md.

Read-mostly SQL over data the hub already has. One card per AGENT: its input_required tasks, owner blockers and unread DMs to the owner
merge into `agent:<id>`; each #ops notice (even one that names an agent) and hub-level things (paused, OAuth, DoD, ring) stay separate
small cards, so that acting on one item never touches another. Test and system
traffic is hidden and only counted. Snooze/done live in ui_acks (kinds needs_snooze: acked_at = the time it returns; needs_done: acked_at =
when, the card returns on newer activity). No model call: every sentence is fixed text filled with real numbers. Titles, summaries and
names are peer content: plain text here, autoescaped by the page, hidden characters revealed."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub import alive, machine_memory
from hub.agents import services
from hub.agents.label import owner_label
from hub.auth.deps import AuthContext
from hub.console import home_cmd, plan_meter, timefmt
from hub.console import service as svc
from hub.console.text import oneline, reveal
from hub.db.audit import audit
from hub.db.conn import Database
from hub.delivery import hook_presence, ladder
from hub.domains.mode import board_mode
from hub.messages import attention
from hub.rooms.errors import HubError
from hub.teams import ask_owner, cardtruth

TEST_AGENT = re.compile(
    r"^(selftest|redteam|val-|zz-|e2e|test-|scratch|jarvis-e2e|jarvis-peer-test)|[-_](e2e|selftest|redteam|scratch)",
    re.I,
)  # also ids like cloud-e2e139
TEST_TEXT = re.compile(
    r"\be2e\b|\(ignore\)|\bselftest\b|\bredteam\b|\bzz-|\bval-", re.I
)  # a notice about throwaway test data
SYSTEM_LINE = re.compile(r"^(connected:|agent \S{1,80} left\b)", re.I)
HUB_KINDS = (
    "directive",
    "paused",
    "oauth",
    "ring",
)  # the non-agent cards (a human must decide or act); the DoD check is a health problem, not a card
HEALTH_HREF = "/dashboard/security"
log = logging.getLogger("hub.console.home")
SNOOZE = "needs_snooze"
DONE = "needs_done"
# NEEDS-SIGNAL, "Dismiss until something new happens": one ui_acks row per part of an item, ref = key + 0x1f + part, and
# acked_at holds that part's mark as it was (a time or a padded message number). Hidden while no part is new or has moved on.
DISMISS = "needs_dismiss"
SUMMARY_MAX = 200
OPS_HOURS = 24


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _zone(app_state: Any) -> ZoneInfo:
    return ZoneInfo(timefmt.zone_of(app_state.settings))


def _text(s: str | None, n: int = SUMMARY_MAX) -> str:
    return oneline(s, n)


def is_test(agent_id: str | None, revoked: bool = False) -> bool:
    return bool(revoked or (agent_id and TEST_AGENT.search(agent_id)))


def _seq(n: int) -> str:
    return f"{n:020d}"


def _short(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def dismissed(gone: dict[str, str], key: str, marks: list[tuple[str, str]]) -> bool:
    return bool(marks) and all(
        (was := gone.get(f"{key}\x1f{part}")) is not None and was >= mark for part, mark in marks
    )


# ---------------------------------------------------------------------------------------------- the aggregator
async def _agent_info(db: Database) -> dict[str, dict[str, Any]]:
    """agent id -> {revoked, team: {id, name, status} | None} (a member's newest non-archived team wins)."""
    out: dict[str, dict[str, Any]] = {}
    for r in await db.fetchall("SELECT id, revoked_at, display_name FROM agents"):
        out[r["id"]] = {
            "revoked": bool(r["revoked_at"]),
            "team": None,
            "display": r["display_name"],
            "role": None,
        }
    for r in await db.fetchall(
        "SELECT tm.agent_id, tm.role_title, t.id, t.name, t.status FROM team_members tm JOIN teams t ON t.id=tm.team_id WHERE tm.removed_at IS NULL"
        " ORDER BY (t.status='archived'), t.created_at DESC"
    ):
        info = out.setdefault(
            r["agent_id"], {"revoked": False, "team": None, "display": None, "role": None}
        )
        if info["team"] is None:
            info["team"] = {"id": r["id"], "name": r["name"], "status": r["status"]}
            info["role"] = r["role_title"]
    return out


def friendly_name(agent: str, info: dict[str, Any] | None) -> str:
    """A person-readable name with the verified id beside it (owner_label): "iMessage GTM tracker lead (id)" for a team
    member, else the display name, else the id alone."""
    if agent == home_cmd.DEFAULT_TARGET:
        return owner_label(agent, "Jarvis")
    i = info or {}
    t, role = i.get("team"), (i.get("role") or "").strip()
    if t and role:
        return owner_label(agent, f"{t['name']} {role[:1].lower() + role[1:]}")
    return owner_label(agent, i.get("display"))


def _asks(data_json: str | None) -> list[str]:
    try:
        d = json.loads(data_json) if data_json else None
    except ValueError:
        return []
    task = d.get("task") if isinstance(d, dict) else None  # a task_update: the card's id, a string
    asks = (d.get("asks") or (task.get("asks") if isinstance(task, dict) else None)) if isinstance(d, dict) else None  # fmt: skip
    return (
        [_text(a, 80) for a in asks[:6] if isinstance(a, str) and a.strip()]
        if isinstance(asks, list)
        else []
    )


ANSWERS_READ = 5  # more unread than this from one agent is not a plain answer


async def _only_answers(
    db: Database, owner: str, room: str, who: str, n: int, skip: str = "[]"
) -> bool:
    """Every unread message of this agent is a plain answer to what he wrote (attention.only_answers)."""
    if n > ANSWERS_READ:
        return False
    said = await db.fetchall(
        "SELECT m.seq, m.body, m.requires_ack, m.created_at, q.sender_id AS root_by FROM messages m LEFT JOIN messages q ON q.id=m.thread_root"
        " WHERE m.room_id=? AND m.sender_id=? AND m.seq NOT IN (SELECT value FROM json_each(?)) AND "
        + services.not_automatic("m.sender_id")
        + " ORDER BY m.seq DESC LIMIT ?",
        (room, who, skip, n),
    )
    for m in said:
        his = await db.fetchone(
            "SELECT created_at FROM messages WHERE room_id=? AND sender_id=? AND seq<? ORDER BY seq DESC LIMIT 1",
            (room, owner, m["seq"]),
        )
        if not attention.only_answers(m["body"], bool(m["requires_ack"]), his["created_at"] if his else None, m["created_at"], m["root_by"] == owner):  # fmt: skip
            return False
    return bool(said)


async def chat_waits(db: Database, now: datetime) -> list[str]:
    """One line for each message that waits in a chat app: it is read when Ayman opens that chat, so it asks nothing of him."""
    info = await _agent_info(db)

    def name(agent: str) -> str:
        return (info.get(agent) or {}).get("display") or agent

    out = []
    for item in await ladder.stuck(db, now, chats=True):
        n, since = item["n"], _parse(item["since"]) or now
        when = (
            "for over a day"
            if now - since > timedelta(days=1)
            else f"since {hook_presence.local_hhmm(item['since'])}"
        )
        what = f"{n} messages" if n > 1 else "1 message"
        out.append(
            f"{name(item['agent_id'])} has {what} from {name(item['sender_id'])} waiting {when} (opens when you open that chat)"
        )
    return out


async def _gather(
    db: Database, owner: str, now: datetime, left_out: Sequence[int] = (), over: Sequence[str] = ()
) -> dict[str, Any]:
    """`left_out`: unread messages that something else on the page already says (claude_view.told). `over`: failure notices
    whose check has since come back green."""
    from hub.dashboard.router import _task_title

    info = await _agent_info(db)
    cards: dict[str, dict[str, Any]] = {}
    hidden = {"test": 0, "system": 0, "items": []}

    def card(agent: str) -> dict[str, Any]:
        i = info.get(agent, {})
        t = i.get("team")
        return cards.setdefault(
            f"agent:{agent}",
            {
                "key": f"agent:{agent}", "kind": "agent", "agent": agent, "name": friendly_name(agent, i),
                "team": {"id": t["id"], "name": t["name"]} if t else None,
                "count": 0, "since": None, "latest_at": None, "summary": "", "asks": [],
                "parts": [], "href": "/dashboard/work", "_dm_room": None, "dm_top": 0, "_ops": [], "marks": [],
            },
        )  # fmt: skip

    def hide(agent: str, why: str, n: int, at: str | None, title: str) -> None:
        hidden[why] += n
        hidden["items"].append(
            {"key": f"{why}:{agent}", "kind": why, "title": title, "count": n, "at": at}
        )

    def usable(agent: str | None) -> bool:
        """False (and the caller hides it) for test agents, revoked agents and archived teams' agents."""
        i = info.get(agent or "", {})
        t = i.get("team")
        return not (is_test(agent, i.get("revoked", False)) or (t and t["status"] == "archived"))

    def add(
        c: dict[str, Any], typ: str, text: str, ref: str, at: str | None, n: int = 1, mark: str = ""
    ) -> None:
        c["parts"].append({"type": typ, "text": text, "ref": ref, "at": at})
        c["marks"].append((f"{typ}:{ref}", mark or at or ""))  # what a Dismiss covers
        c["count"] += n
        if at:
            if not c["since"] or at < c["since"]:
                c["since"] = at
            if not c["latest_at"] or at >= c["latest_at"]:
                c["latest_at"] = at
                c["summary"] = text

    # 1. tasks waiting for input
    for r in await db.fetchall(
        "SELECT t.message_id, t.assignee_id, t.updated_at, m.sender_id, m.body, m.data FROM tasks t JOIN messages m ON m.id=t.message_id"
        " LEFT JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
        f" WHERE t.state='input_required' AND NOT {ask_owner.PENDING_SQL} AND (t.team_id IS NULL OR {cardtruth.HELD_SQL}) ORDER BY t.updated_at DESC LIMIT 50",
        (cardtruth.held_cut(now),),
    ):
        who = r["assignee_id"] or (r["sender_id"] if r["sender_id"] != owner else None)
        title = _text(_task_title(r["body"], r["data"]))
        if not who:
            continue
        if not usable(who):
            hide(who, "test", 1, r["updated_at"], title)
            continue
        c = card(who)
        add(c, "task", f"Task “{title}” is waiting for input", r["message_id"], r["updated_at"])
        for a in _asks(r["data"]):
            if a not in c["asks"]:
                c["asks"].append(a)
    # 2. unresolved blockers that wait on the owner
    for r in await db.fetchall(
        "SELECT b.id, b.reason, b.created_at, t.assignee_id, m.body, m.data FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id"
        " JOIN messages m ON m.id=t.message_id WHERE b.on_kind='owner' AND b.resolved_at IS NULL"
        f" AND NOT {ask_owner.PENDING_SQL} AND {cardtruth.HELD_SQL} ORDER BY b.created_at DESC LIMIT 50",
        (cardtruth.held_cut(now),),
    ):
        who = r["assignee_id"]
        if not who:
            continue
        if not usable(who):
            hide(who, "test", 1, r["created_at"], _text(r["reason"], 80))
            continue
        add(card(who), "blocker", f"Blocked on you: {_text(r['reason'])}", r["id"], r["created_at"])
    # 3. unread DMs to the owner, one group per sender
    skip = json.dumps(list(left_out))
    for r in await db.fetchall(
        "SELECT m.sender_id AS id, mb.room_id AS room, COUNT(*) AS n, MIN(m.created_at) AS first, MAX(m.created_at) AS last,"
        " MAX(m.seq) AS top FROM members mb JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
        " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.sender_id != mb.agent_id AND "
        + services.not_automatic("m.sender_id")
        + ""
        " WHERE mb.agent_id=? AND m.seq NOT IN (SELECT value FROM json_each(?)) GROUP BY m.sender_id, mb.room_id",
        (owner, skip),
    ):
        who = r["id"]
        if not usable(who):
            hide(who, "test", r["n"], r["last"], f"{r['n']} unread from {who}")
            continue
        if await _only_answers(db, owner, r["room"], who, r["n"], skip):
            continue  # it stays unread in Chat; there is nothing in it for him to answer
        newest = await db.fetchone("SELECT body FROM messages WHERE seq=?", (r["top"],))
        if newest and TEST_TEXT.search(newest["body"] or ""):  # a probe says so in its text
            hide(who, "test", r["n"], r["last"], f"{r['n']} unread from {who}")
            continue
        c = card(who)
        add(
            c,
            "dm",
            _text(newest["body"] if newest else ""),
            r["room"],
            r["last"],
            r["n"],
            _seq(r["top"]),
        )
        if r["first"] and (not c["since"] or r["first"] < c["since"]):
            c["since"] = r["first"]
        c["left_out"] = list(left_out)
        c["_dm_room"], c["dm_top"] = r["room"], max(c["dm_top"], r["top"])
        c["href"] = f"/dashboard/channels/{r['room']}"
    # TASK-232: a permission prompt nobody has answered (from the hooks' own report; gone as soon as the session works again)
    for who, since_at in await hook_presence.long_waits(db):
        if usable(who):
            text = f"Waits on a permission prompt since {hook_presence.local_hhmm(since_at)}"
            add(card(who), "permission", text, who, since_at)
    # TASK-234: the last rung of the wake ladder (shown here only; gone as soon as it is read)
    for item in await ladder.stuck(db):
        who = item["agent_id"]
        if usable(who):
            minutes = max(1, int((now - (_parse(item["since"]) or now)).total_seconds() // 60))
            n = item["n"]
            what = f"{n} messages" if n > 1 else "a message"
            text = f"Has not read {what} from {item['sender_id']} for {minutes} min: check that it is running"
            add(card(who), "unread", text, item["sender_id"], item["since"], mark=_seq(item["top"]))
    # 4. #ops notices: system chatter is hidden; each of the rest is its own small card, also when it names an agent: merged into
    # the agent's card it moved or vanished with whatever was done to that agent's other items
    acked = await _acked(db, owner, "ops_alert")
    since = _iso(now - timedelta(hours=OPS_HOURS))
    standalone: list[dict[str, Any]] = []
    for r in await db.fetchall(
        "SELECT id, body, created_at, json_extract(data,'$.alert') AS alert, json_extract(data,'$.kind') AS data_kind FROM messages"
        " WHERE room_id IN ('room-ops','dm:ayman:system') AND kind='system'"
        " AND COALESCE(json_extract(data,'$.alert'),'') NOT IN ('daily_digest','owner_ask','permission_wait','ladder_stuck','quota_hold','plan_normal','plan_conserve','plan_exhausted','connector_disconnected','unread_cleared','reach_all_ok','reach_failures')"
        " AND (created_at > ? OR json_extract(data,'$.open')=1) ORDER BY json_extract(data,'$.open') IS 1 DESC, seq DESC LIMIT 80",
        (since,),
    ):
        body = r["body"] or ""
        if r["id"] in acked or str(r["alert"] or "").endswith("_recovered") or r["alert"] in over:
            continue
        # NEEDS-SIGNAL: "Needs you: <task>" repeats the task's own row; an identity restore is already repaired
        if (
            str(r["alert"] or "").startswith("needs-you:")
            or r["data_kind"] == "team_identity_restored"
        ):
            hide("ops", "system", 1, r["created_at"], _text(body, 80))
            continue
        if SYSTEM_LINE.match(body.strip()):
            hide("ops", "system", 1, r["created_at"], _text(body, 80))
            continue
        if TEST_TEXT.search(body):
            hide("ops", "test", 1, r["created_at"], _text(body, 80))
            continue
        standalone.append(
            {
                "key": f"ops:{r['id']}", "kind": "ops", "agent": None, "team": None, "count": 1,
                "since": r["created_at"], "latest_at": r["created_at"], "summary": _text(body),
                "asks": [], "parts": [{"type": "notice", "text": _text(body), "ref": r["id"]}],
                "href": "", "_ops": [r["id"]], "body": reveal(body).strip(),  # in full: only the preview line is cut
                "marks": [("item", "")],
            }
        )  # fmt: skip
    # TASK-241: questions waiting for one tap (shown from the ask's own row; the options are exactly what an answer carries)
    for q in await ask_owner.open_asks(db, now):
        who = q["asker_id"]
        if not usable(who):
            hide(who, "test", 1, q["created_at"], _text(q["question"], 80))
            continue
        standalone.append(
            {
                "key": f"ask:{q['id']}", "kind": "ask", "agent": None, "team": None, "count": 1, "since": q["created_at"],
                "latest_at": q["created_at"], "summary": q["question"], "asks": [], "parts": [], "href": "", "_ops": [], "marks": [("item", "")],
                # the verified id is part of the name; a connector from outside says so too
                "title": f"{friendly_name(who, info.get(who))} asks you"
                + (f" · {q['trust_tier']} connector" if q["trust_tier"] in ("public", "external") else ""),
                "ask": {
                    "id": q["id"], "from": who, "question": q["question"], "options": q["options"],
                    "card": _text(q["card_title"], 80) if q["card_title"] else "", "default": q["default_option"], "deadline": ask_owner.hhmm(q["deadline"]),
                },
            }
        )  # fmt: skip
    for q in await ask_owner.late_taps(db, now):
        title = f"{friendly_name(q['asker_id'], info.get(q['asker_id']))} asked you"
        standalone.append(
            {
                "key": f"ask:{q['id']}", "kind": "ask", "agent": None, "team": None, "count": 1, "since": q["late_at"],
                "latest_at": q["late_at"], "summary": q["text"], "asks": [], "parts": [], "href": "", "_ops": [], "marks": [("late", "")],
                "title": title, "ask": {"from": q["asker_id"], "question": q["question"], "late": q["text"]},
            }
        )  # fmt: skip
    return {"agents": list(cards.values()), "standalone": standalone, "hidden": hidden}


async def _acked(db: Database, owner: str, kind: str) -> set[str]:
    return {
        r["ref"]
        for r in await db.fetchall(
            "SELECT ref FROM ui_acks WHERE owner_id=? AND kind=?", (owner, kind)
        )
    }


async def _ack_times(db: Database, owner: str, kind: str) -> dict[str, str]:
    return {
        r["ref"]: r["acked_at"]
        for r in await db.fetchall(
            "SELECT ref, acked_at FROM ui_acks WHERE owner_id=? AND kind=?", (owner, kind)
        )
    }


def _finish(c: dict[str, Any], now: datetime) -> dict[str, Any]:
    ag = c.get("agent")
    n = c["count"]
    if c["kind"] == "agent":
        has_task = any(p["type"] in ("task", "blocker") for p in c["parts"])
        c["title"] = (
            f"Your {c['name']} {'is waiting for your answer' if has_task else 'wrote to you'}"
        )
        c["tip"] = ag
    else:
        c["title"] = c.get("title") or c["summary"]
    # TASK-178: the row's one-line title is what is being asked (the task title, else the newest message), not a sentence about the agent
    c["short"] = (
        _text(
            re.sub(
                r"^Task [“\"](.+)[”\"] is waiting for input$",
                r"\1",
                next(
                    (p["text"] for p in c["parts"] if p["type"] in ("task", "blocker")),
                    c["summary"],
                ),
            ),
            70,
        )
        if c["kind"] == "agent"
        else _text(c["title"], 90)
    )
    c["age"] = svc.ago(c["since"], now) if c["since"] else "now"
    c["count"] = n
    c["actions"] = {"answer": c["href"], "snooze": ["tonight", "tomorrow"], "done": True}
    return {k: v for k, v in c.items() if not k.startswith("_")}


async def _needs_items(
    db: Database, app_state: Any, owner: str, now: datetime, *, on_home: bool = False
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """The visible Needs-you cards (newest first), how many are snoozed, and the gather result (hidden test/system events).
    `on_home`: for Home, which has a row of its own for an account that is signed out (with the new Board on)."""
    from hub.console import claude_view

    rows = on_home and await board_mode(db, app_state.settings.board) == "on"
    left_out = await claude_view.told(db, app_state, owner, now, shown=rows)
    over = [a for a in ("public_exposure_failed",) if svc.over(app_state, a)]
    g = await _gather(db, owner, now, left_out, over)
    # hub-level cards (paused / OAuth / DoD / ring) reuse the existing computed inbox
    hubby: list[dict[str, Any]] = []
    paused = await db.fetchone("SELECT updated_at FROM hub_state WHERE key='paused'")
    for it in await svc.needs_you(db, app_state, owner):
        if it["kind"] in HUB_KINDS:
            # a later pause is a new one; the others change exactly when their words do
            since_pause = paused["updated_at"] if it["kind"] == "paused" and paused else ""
            hubby.append(
                {
                    "key": it.get("key") or it["kind"], "kind": it["kind"], "agent": None, "team": None, "count": 1, "since": None, "latest_at": None,
                    "summary": _text(it["text"]), "title": _text(it["text"]), "asks": [], "parts": [], "href": it.get("href") or "",
                    "_ops": [], "marks": [(f"text:{_short(it['text'])}", since_pause)],
                }
            )  # fmt: skip
    snoozes, gone = await _ack_times(db, owner, SNOOZE), await _ack_times(db, owner, DISMISS)
    visible, snoozed = [], 0
    for c in g["agents"] + g["standalone"] + hubby:
        until = snoozes.get(c["key"])
        if until and until > _iso(now):
            snoozed += 1
            continue
        if dismissed(gone, c["key"], c["marks"]):
            continue
        visible.append(c)
    visible.sort(
        key=lambda c: c["latest_at"] or "", reverse=True
    )  # hub-level cards (no time) come last
    items = [_finish(c, now) for c in visible]
    return items, snoozed, g


async def needs_count(db: Database, app_state: Any, owner: str) -> int:
    """How many Needs-you rows are open: the one number behind the Needs-you pill, the card and the nav badge."""
    from hub.console import needs_card

    return (await needs_card.build(db, app_state, owner, datetime.now(UTC)))["count"]


# ---------------------------------------------------------------------------------------------- the build
async def hidden_events(db: Database, app_state: Any, owner: str) -> dict[str, Any]:
    """The test and system traffic Home keeps off "Needs you": Settings, System lists it (NIGHT-1 item 13)."""
    _items, _snoozed, g = await _needs_items(db, app_state, owner, datetime.now(UTC), on_home=True)  # fmt: skip
    hid = g["hidden"]
    return {
        "count": hid["test"] + hid["system"],
        "test": hid["test"],
        "system": hid["system"],
        "items": hid["items"][:60],
    }


async def build(
    db: Database,
    app_state: Any,
    ctx: AuthContext,
    now: datetime | None = None,
    include_hidden: bool = False,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    owner = ctx.agent_id
    zone = _zone(app_state)
    local = now.astimezone(zone)
    items, snoozed, g = await _needs_items(db, app_state, owner, now, on_home=True)
    hid = g["hidden"]
    from hub.console.setup import steps_left

    left = await steps_left(db, app_state)
    teams = await _teams(db, owner)
    from hub.console import claude_view, needs_card

    out = await claude_view.teams_out(db, app_state, now)
    teams = [t | {"signed_out": out.get(t["id"], "")} for t in teams]
    online = await _online_count(db)
    done_today = await _done_today(db, now, zone)
    pass_n = await _librarian_passes(db, now, zone)
    bar = await svc.status_bar(db, app_state, owner)
    system, health = bar["system"], bar["system"]["problems"]
    card = await needs_card.build(db, app_state, owner, now, gathered=(items, snoozed))
    card["system_items"] += await health_items(db, owner, system["problems"], now)
    card["system"] = len(card["system_items"])
    needs = {
        "items": items,
        "card": card,
        "hidden": {
            "count": hid["test"] + hid["system"], "test": hid["test"], "system": hid["system"],
            "items": hid["items"][:60] if include_hidden else [],
        },
        "snoozed": snoozed,
        "setup": {"steps_left": left, "href": "/dashboard/setup"} if left else None,
    }  # fmt: skip
    return {
        "greeting": greeting(local), "tiles": tiles(card["rows"], teams, online, system), "system": system, "done_today": done_today,
        "now": _iso(now), "date_label": f"{local:%A} {local.day} {local:%B}", "time_label": timefmt.clock(local),
        "briefing": briefing(items, done_today, pass_n, online, health),
        "needs": needs, "teams": teams,
        "earlier": await _earlier(db, now, zone, done_today),
        "attention": await attention.status(db) if attention.ON else None,  # TASK-244: counts only
        "online_count": online, "health": health,
        "plan": await plan_meter.meters(db, app_state, zone, now),  # PLAN-METER
    }  # fmt: skip


def greeting(local: datetime) -> str:
    return (
        "Good morning"
        if local.hour < 12
        else "Good afternoon"
        if local.hour < 18
        else "Good evening"
    )


def tiles(
    items: list[dict[str, Any]], teams: list[dict[str, Any]], online: int, system: dict[str, Any]
) -> dict[str, Any]:
    """The four tiles on Home. Every number comes from the same data as the list under it, so the tile and the list agree."""
    oldest = None
    dated = [i for i in items if i.get("since")]
    if dated:
        oldest = min(dated, key=lambda i: i["since"])
    blocked = sum(1 for t in teams if t["status"] in ("paused", "failed"))
    running = sum(1 for t in teams if t["status"] == "running")
    if not teams:
        t_sub = "none yet"
    elif blocked:
        t_sub = f"{blocked} blocked"
    elif running == len(teams):
        t_sub = "running" if len(teams) == 1 else "all running"
    else:
        t_sub = f"{running} running"
    n = system["n"]
    return {
        "needs": {
            "n": len(items),
            "sub": f"oldest {oldest['age']} ago" if oldest else "all clear",
            "href": "#needs",
        },
        "teams": {"n": len(teams), "sub": t_sub, "bad": bool(blocked), "href": "/dashboard/work"},
        "agents": {"n": online, "sub": "online now", "href": "/dashboard/agents"},
        "system": {
            "n": n,
            "sub": f"need a look · {system['healthy']} healthy" if n else "all healthy",
            "href": "/dashboard/security",
        },
    }


# ---------------------------------------------------------------------------------------------- the top-bar pills
def _s(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def needs_tip(waiting: int, oldest: str = "") -> str:
    """The sentence behind the Needs-you number: always made from the number that is shown."""
    if not waiting:
        return "Nothing is waiting on you."
    tip = f"{_s(waiting, 'thing')} waiting on you: questions, approvals and sign-ups."
    return tip + (f" Oldest: {oldest}." if oldest else "")


def pills(t: dict[str, Any], rows: list[dict[str, Any]], teams: list[dict[str, Any]], healthy: int,
          pushes: dict[str, Any] | None) -> list[dict[str, Any]]:  # fmt: skip
    """HOME-LAYOUT-A: the four counts in the top bar of every page, each with a sentence that explains it. `t` = tiles()."""
    waiting, total = t["needs"]["n"], t["teams"]["n"]
    running = sum(1 for x in teams if x["status"] == "running")
    dated = [r for r in rows if r.get("since")]
    need = needs_tip(waiting, min(dated, key=lambda r: r["since"])["age"] if dated else "")
    team = (
        f"{running} of {_s(total, 'team')} running. Paused and stopped teams are not counted as running."
        if total else "No teams yet."
    )  # fmt: skip
    online, bad = t["agents"]["n"], t["system"]["n"]
    system = (
        f"{_s(bad, 'system check')} need{'s' if bad == 1 else ''} a look, {healthy} healthy."
        if bad else f"All systems OK: {healthy} healthy."
    )  # fmt: skip
    if pushes:
        system += f" Pushes today: {pushes['pushes']} of {pushes['budget']}."
        system += " Quiet hours on." if pushes["quiet"] else ""
        system += f" {pushes['held']} more held." if pushes["held"] else ""
    return [
        {"key": "needs", "label": "Needs you", "value": str(waiting), "warn": waiting > 0, "href": "/dashboard#needs", "tip": need},
        {"key": "teams", "label": "Teams", "value": f"{running}/{total}", "warn": False, "href": t["teams"]["href"], "tip": team},
        {"key": "agents", "label": "Agents", "value": str(online), "warn": False, "href": t["agents"]["href"],
         "tip": f"{_s(online, 'agent')} online now (seen in the last few minutes)."},
        {"key": "system", "label": "System", "value": str(bad), "warn": bad > 0, "href": t["system"]["href"], "tip": system},
    ]  # fmt: skip


async def top_pills(
    db: Database, app_state: Any, owner: str, system: dict[str, Any], now: datetime
) -> tuple[int, list[dict[str, Any]]]:
    """(Needs-you rows open, the pills), from the same data the Home tiles used."""
    from hub.console import needs_card

    card = await needs_card.build(db, app_state, owner, now, on_home=True)
    teams = [
        {"status": r["status"]}
        for r in await db.fetchall("SELECT status FROM teams WHERE status != 'archived'")
    ]
    count = card["count"]
    if await board_mode(db, app_state.settings.board) == "on":  # the new Home's two lists
        from hub.console import stream_view
        from hub.console.waiting import waiting

        found = await waiting(db, app_state, owner, now)
        count = found.count
        if not await stream_view.on(db):  # the old Home lists what only is to read, too
            count += len(found.read)
    t = tiles(card["rows"], teams, await _online_count(db), system)
    t["needs"]["n"] = count
    pushes = await attention.status(db) if attention.ON else None
    return count, pills(t, card["rows"], teams, system["healthy"], pushes)


# ---------------------------------------------------------------------------------------------- briefing text
def headline(n: int) -> str:
    if n == 0:
        return "Nothing needs you."
    if n == 1:
        return "One thing needs you. Everything else is running."
    return f"{n} things need you."


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def health_sentence(health: list[dict[str, Any]]) -> str:
    """One plain sentence about what is wrong ("The Brain indexer is down and backups haven't run yet."), "" when nothing is."""
    clauses = [h["text"] for h in health if h.get("text")]
    if not clauses:
        return ""
    s = _join(clauses)
    return s[:1].upper() + s[1:] + "."


def briefing(
    items: list[dict[str, Any]],
    done_today: list[dict[str, Any]],
    passes: int,
    online: int,
    health: list[dict[str, Any]],
) -> dict[str, Any]:
    """Short sentences in a fixed order: what needs you (by team) -> what got done today -> who is online -> problems."""
    parts: list[str] = []
    if items:
        who = [f"your {i['name']}" if i.get("name") else i["title"] for i in items]
        shown = who[:3]
        more = len(who) - 3
        if len(items) == 1 and items[0].get("name"):
            parts.append(items[0]["title"] + ".")
        else:
            parts.append(
                "Waiting on you: " + _join(shown + ([f"{more} more"] if more > 0 else [])) + "."
            )
    else:
        parts.append("No one is waiting on you.")
    if done_today:
        titles = ", ".join(f"“{d['title']}”" for d in done_today[:3])
        n = len(done_today)
        parts.append(f"Finished today: {titles}{' and more' if n > 3 else ''}.")
    if passes:
        parts.append(
            f"The librarian finished {passes} review pass{'es' if passes != 1 else ''} today."
        )
    parts.append(
        f"{online} agent{'s' if online != 1 else ''} {'are' if online != 1 else 'is'} online."
    )
    problems = health_sentence(health)
    if problems:
        parts.append(problems)
    return {
        "headline": headline(len(items)), "needs_count": len(items),
        "tone": "attention" if items else "quiet", "paragraph": " ".join(parts),
        "health": problems, "health_href": HEALTH_HREF,
    }  # fmt: skip


# ---------------------------------------------------------------------------------------------- the rest of the page data
async def _teams(db: Database, owner: str = "ayman") -> list[dict[str, Any]]:
    out = []
    for t in await db.fetchall(
        "SELECT id, name, status, lead_agent_id, room_id FROM teams WHERE status != 'archived' ORDER BY created_at"
    ):
        mem = await db.fetchone(
            "SELECT COUNT(*) n, SUM(CASE WHEN p.status IN ('idle','busy','blocked') THEN 1 ELSE 0 END) up FROM team_members tm"
            " LEFT JOIN presence p ON p.agent_id=tm.agent_id WHERE tm.team_id=? AND tm.removed_at IS NULL",
            (t["id"],),
        )
        d = await db.fetchone(
            "SELECT g.id, g.title FROM goals g WHERE g.team_id=? AND g.archived_at IS NULL AND g.status='active'"
            " ORDER BY g.updated_at DESC LIMIT 1",
            (t["id"],),
        )
        directive = None
        if d:
            pr = await db.fetchone(
                "SELECT COUNT(*) total, SUM(CASE WHEN state='completed' THEN 1 ELSE 0 END) done FROM tasks WHERE goal_id=?",
                (d["id"],),
            )
            total, done = (pr["total"] or 0, pr["done"] or 0) if pr else (0, 0)
            directive = {
                "title": _text(d["title"], 120),
                "done": done,
                "total": total,
                "pct": round(100 * done / total) if total else 0,
            }
        latest = None
        if t["lead_agent_id"]:
            from hub.rooms.service import dm_room_id

            rooms = [r for r in (t["room_id"], dm_room_id(owner, t["lead_agent_id"])) if r]
            m = await db.fetchone(
                f"SELECT body, created_at FROM messages WHERE sender_id=? AND kind='text' AND room_id IN ({','.join('?' * len(rooms))})"
                " ORDER BY created_at DESC LIMIT 1",
                (t["lead_agent_id"], *rooms),
            )
            if m:
                latest = {"text": _text(m["body"], 140), "at": m["created_at"]}
        out.append(
            {
                "latest": latest,
                "id": t["id"], "name": _text(t["name"], 80), "status": t["status"], "lead": t["lead_agent_id"],
                "members": (mem["n"] if mem else 0) or 0, "online": (mem["up"] if mem else 0) or 0,
                "href": f"/dashboard/work/teams/{t['id']}", "directive": directive,
            }
        )  # fmt: skip
    return out


async def _online_count(db: Database) -> int:
    rows = await svc.online_agents(db)
    return sum(1 for a in rows if not is_test(a["id"]))


def _today_start(now: datetime, zone: ZoneInfo) -> str:
    local = now.astimezone(zone)
    return _iso(local.replace(hour=0, minute=0, second=0, microsecond=0))


async def _done_today(db: Database, now: datetime, zone: ZoneInfo) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT id, title, updated_at, team_id FROM goals WHERE status='done' AND updated_at >= ? ORDER BY updated_at DESC LIMIT 10",
        (_today_start(now, zone),),
    )
    return [{"id": r["id"], "title": _text(r["title"], 90), "at": r["updated_at"]} for r in rows]


async def _librarian_passes(db: Database, now: datetime, zone: ZoneInfo) -> int:
    r = await db.fetchone(
        "SELECT COUNT(*) n FROM messages m JOIN rooms r ON r.id=m.room_id WHERE r.name='#brain-updates' AND m.sender_id='librarian'"
        " AND m.created_at >= ?",
        (_today_start(now, zone),),
    )
    return int(r["n"]) if r else 0


# plain-words clause for each status-bar key, per state: (needs a look, down). A warning never reads as "is down"; healthy and
# "off" items never get here.
HEALTH_WORDS = {
    "neo4j": ("the knowledge graph needs a look", "the knowledge graph is down"),
    "brain-indexer": ("the Brain indexer needs a look", "the Brain indexer is down"),
    "exposure": ("public access has not been checked yet", "public access is failing"),
    "slack": ("Slack needs a look", "Slack is down"),
    "email": ("email needs a look", "email is down"),
    "hub-node": ("the agent launcher on the Mac Mini had a failed wake", "the agent launcher on the Mac Mini is down"),
    "mini-worker": ("the helper worker needs a look", "the helper worker is down"),
    "selftest": ("the nightly self-check is failing", "the nightly self-check is not running"),  # its FAIL is a warning
    "neo4j-agent": ("the agents' knowledge graph needs a look", "the agents' knowledge graph is down"),
    "tailscaled": ("Tailscale needs a look", "Tailscale is down"),
    "fseventsd": (machine_memory.SAID, "the macOS file-event service is down"),
    "librarian-start": ("the Brain librarian is stopped at a startup question; see scripts/librarian.sh status on the Mini", "the Brain librarian is down"),
}  # fmt: skip
DOD_WORDS = "a definition-of-done check is failing"
# the node row warns for more than a failed wake: (how its detail reads, the words for that state)
NODE_WARNINGS = (
    ("restarting", "the agent launcher on the Mac Mini is restarting"),
    ("hub db unreadable", "the agent launcher on the Mac Mini could not be checked"),
    (
        "last wake got no result",
        "the agent launcher on the Mac Mini sent a wake that got no result",
    ),
)


async def _health(db: Database, app_state: Any, owner: str) -> list[dict[str, Any]]:
    """Problems only, in plain words ("text" is a clause that starts lower-case); [] when all is well. Never a raw "label: value"."""
    bar = await svc.status_bar(db, app_state, owner)
    return bar["system"]["problems"]


# plain labels for the System panel: key -> (group, label). Anything not listed lands in "Core services" under its own label.
PANEL = {
    "hub": ("core", "Hub (messaging)"), "neo4j": ("core", "Brain graph"), "brain-indexer": ("core", "Brain indexer (Drive sync)"),
    "hub-node": ("core", "Host node (wakes, tmux)"), "mini-worker": ("core", "Helper worker"), "selftest": ("core", "Nightly self-check"),
    "neo4j-agent": ("core", "Agents' knowledge graph"), "tailscaled": ("core", "Tailscale"),
    "fseventsd": ("core", "macOS file events"), "librarian-start": ("core", "Brain librarian"),
    "exposure": ("safety", "Exposure (nothing public)"), "backup": ("safety", "Last backup"), "dod": ("safety", "Definition-of-done checks"),
    "pipeline": ("safety", "Team pipelines"), "undeliverable": ("safety", "Messages that can be delivered"), "wakeless": ("safety", "Agents that can be woken"),
    "brain-blind": ("safety", "Agents that can read the Brain"),
    "values": ("safety", "Values up to date"),
    "slack": ("bridges", "Slack (Spectre)"), "ring": ("bridges", "Slack ring (wakes Instinct)"), "email": ("bridges", "Email"),
}  # fmt: skip
GROUPS = (("core", "Core services"), ("safety", "Safety"), ("bridges", "Bridges"))


def _row_text(it: dict[str, Any]) -> str:
    if it["key"] == "backup":
        return "none yet" if it["text"] == "none" else f"{it['text']} ago"
    if it["key"] == "hub" and it["state"] == "warn":
        return "paused"
    if it["key"] == "ring" and it["state"] == "bad":
        return "sign-in expired"
    return {"ok": "OK", "off": "off", "warn": "needs a look", "bad": "down"}.get(it["state"], "")


async def system_panel(db: Database, app_state: Any, items: list[dict[str, Any]]) -> dict[str, Any]:
    """The grouped System panel (TASK-178) from the status-bar items: what needs a look (plain words + a link), then every check by group."""
    try:
        from hub.console.dod import dod_view

        dod_n = int((await dod_view(db, app_state))["bad"])
    except Exception:  # an unreadable DoD must not break a page
        dod_n = 0
    items = [dict(i) for i in items]
    if dod_n:
        items.append(
            {
                "key": "dod",
                "label": "definition of done",
                "state": svc.WARN,
                "text": f"{dod_n} failing",
                "href": "/dashboard/security#dod",
            }
        )
    try:  # TASK-188: a member active for over an hour with no open pipeline task (it read so at its session start)
        from hub.teams import discipline

        untracked = await discipline.needs_a_look(db)
    except Exception:  # a missing table or a bad row must not break a page
        untracked = []
    if untracked:
        items.append(
            {
                "key": "pipeline",
                "label": "team pipelines",
                "state": svc.WARN,
                "text": f"{len(untracked)} untracked",
                "href": f"/dashboard/work/teams/{untracked[0]['team_id']}",
            }
        )
    try:  # WAKE-GAP: an agent with no way to be woken reads a message only at its next turn
        from hub.agents import wakeless

        deaf = await wakeless.agents(db)
    except Exception:  # a bad row must not break a page
        deaf = []
    if deaf:
        items.append(
            {
                "key": "wakeless",
                "label": "agents that cannot be woken",
                "state": svc.WARN,
                "text": f"{len(deaf)} cannot be woken",
                "href": HEALTH_HREF,
            }
        )
    try:  # DELIVERY-LOOP C: the host could not ring these agents after every retry: said with the agent and the reason
        from hub.delivery import ladder as wake_ladder

        stuck_rings = await wake_ladder.undeliverable(db)
    except Exception:  # a missing table or a bad row must not break a page
        stuck_rings = []
    if stuck_rings:
        items.append(
            {
                "key": "undeliverable",
                "label": "messages that could not be delivered",
                "state": svc.BAD,
                "text": f"{len(stuck_rings)} agents",
                "href": HEALTH_HREF,
            }
        )
    try:  # BRAIN-BLIND: reported by the host for a member that holds brain:read
        blind = await db.fetchall(
            # only members that are still there: a retired or removed one is not named
            "SELECT s.key, s.value FROM hub_state s WHERE s.key LIKE 'brain_blind:%' AND EXISTS (SELECT 1 FROM team_members m"
            " JOIN agents a ON a.id=m.agent_id AND a.revoked_at IS NULL WHERE m.agent_id=substr(s.key, 13) AND m.removed_at IS NULL)"
            " ORDER BY s.key LIMIT 5"
        )
    except Exception:  # a bad row must not break a page
        blind = []
    if blind:
        items.append(
            {
                "key": "brain-blind",
                "label": "agents that cannot read the Brain",
                "state": svc.WARN,
                "text": f"{len(blind)} cannot",
                "href": HEALTH_HREF,
            }
        )
    try:  # VALUES: a reading past its age, or a stored value nobody listed, is said and never shown as current
        from hub import values
        from hub.machines import vitals

        stale = await values.panel_words(db, app_state, datetime.now(UTC), vitals.back_since())
    except Exception:  # a bad row must not break a page
        log.warning("the values' ages could not be read", exc_info=True)
        stale = ""
    if stale:
        items.append(
            {
                "key": "values",
                "label": "values not up to date",
                "state": svc.WARN,
                "text": "not up to date",
                "href": HEALTH_HREF,
            }
        )
    problems: list[dict[str, Any]] = []
    for it in items:
        # a paused hub and the expired ring session are Needs-you cards (a person must act), so not repeated as problems
        if it["state"] not in (svc.WARN, svc.BAD) or it["key"] in ("online", "hub", "ring"):
            continue
        if it["key"] == "backup":
            text = (
                "backups haven't run yet"
                if it["text"] == "none"
                else f"the last backup was {it['text']} ago"
            )
        elif it["key"] == "dod":
            text = DOD_WORDS if dod_n == 1 else f"{dod_n} definition-of-done checks are failing"
        elif it["key"] == "wakeless":
            text = (
                f"{deaf[0]} cannot be woken"
                if len(deaf) == 1
                else f"{len(deaf)} agents cannot be woken ({', '.join(deaf[:3])}{'...' if len(deaf) > 3 else ''})"
            )
        elif it["key"] == "brain-blind":
            why = {
                "missing": "its session has no Brain server",
                "silent": "the Brain server does not answer",
            }
            text = "; ".join(
                f"{r['key'].partition(':')[2]} cannot search or read the notes ({why.get(r['value'], 'unknown')})"
                for r in blind[:3]
            )
        elif it["key"] == "values":
            text = stale
        elif it["key"] == "undeliverable":
            first = stuck_rings[0]
            text = (
                f"{first['agent_id']} cannot be woken ({first['reason']}): {first['n']} message(s) wait for its next turn"
                if len(stuck_rings) == 1
                else f"{len(stuck_rings)} agents cannot be woken ({', '.join(x['agent_id'] for x in stuck_rings[:3])}): their messages wait for the next turn"
            )
        elif it["key"] == "pipeline":
            n = len(untracked)
            text = (
                f"{untracked[0]['agent_id']} has been working for over an hour without a pipeline task in {untracked[0]['team']}"
                if n == 1
                else f"{n} agents have been working for over an hour without a pipeline task"
            )
        else:
            words = HEALTH_WORDS.get(it["key"])
            text = words[it["state"] == svc.BAD] if words else "a background service needs a look"
            if it["key"] == "hub-node" and it["state"] == svc.WARN:
                tip = it.get("tip") or ""
                text = next((said for mark, said in NODE_WARNINGS if mark in tip), text)
        problems.append(
            {"key": it["key"], "label": it["label"], "state": it["state"], "text": text, "title": PANEL.get(it["key"], ("", it["label"]))[1],
             "href": it.get("href") or HEALTH_HREF, "action": "Fix" if it["key"] in ("slack", "email", "exposure") else "View"}
        )  # fmt: skip
    seen: set[str] = set()
    problems = [h for h in problems if not (h["text"] in seen or seen.add(h["text"]))]
    groups = []
    for gk, title in GROUPS:
        rows = [
            {
                "label": PANEL.get(i["key"], (gk, i["label"]))[1],
                "text": _row_text(i),
                "state": i["state"],
                "tip": i.get("tip") or "",
            }
            for i in items
            if i["key"] != "online"
            and PANEL.get(i["key"], ("core", ""))[0] == gk
            and (i["state"] != "off" or gk == "bridges")
        ]
        if not rows:
            rows = [{"label": "Not set up", "text": "", "state": "off", "tip": ""}]
        if gk == "safety" and not any(r["label"] == "Exposure (nothing public)" for r in rows):
            rows.insert(0, {"label": "Exposure (nothing public)", "text": "off", "state": "off"})
        groups.append({"title": title, "rows": rows})
    try:  # phase 7, in practice: what would have a card
        from hub.machines import incidents

        would = await incidents.would_open(db)
    except Exception:  # a missing table or a bad row must not break a page
        would = []
    if would:
        rows = [{"label": "Would open a card", "text": t, "state": "off", "tip": ""} for t in would]
        groups.append({"title": "What repeats", "rows": rows})
    healthy = sum(1 for g in groups for r in g["rows"] if r["state"] == "ok")
    return {"problems": problems, "n": len(problems), "groups": groups, "healthy": healthy}


async def health_items(
    db: Database, owner: str, problems: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    """The health problems as items of the Needs-you system list, without those snoozed or dismissed. A dismissed one comes back
    when its words change; the backup's age counts up by itself, so only its state counts there."""
    snoozes, gone = await _ack_times(db, owner, SNOOZE), await _ack_times(db, owner, DISMISS)
    out = []
    for p in problems:
        key = f"health:{p['key']}"
        part = _short(p["state"] if p["key"] == "backup" else f"{p['state']}:{p['text']}")
        if snoozes.get(key, "") > _iso(now) or dismissed(gone, key, [(part, "")]):
            continue
        out.append(
            {"key": key, "text": p["text"], "seen": _short(key + part), "marks": [(part, "")]}
        )
    return out


def _episodic(key: str) -> bool:
    """Items that are a state of the system: it ends and comes again in the same words."""
    return key.startswith(("health:", "directive")) or key in HUB_KINDS or key == "dod"


async def forget_recovered(db: Database, app_state: Any, owner: str) -> None:
    """A Dismiss is of one occurrence: once a system item is gone, its dismissal goes too, so the next one shows."""
    refs = {ref: ref.split("\x1f")[0] for ref in await _ack_times(db, owner, DISMISS)}
    held = {k for k in refs.values() if _episodic(k)}
    if not held:
        return
    present = {
        it.get("key") or it["kind"]
        for it in await svc.needs_you(db, app_state, owner)
        if it["kind"] in HUB_KINDS
    }
    bar = await svc.status_bar(db, app_state, owner)
    present |= {f"health:{p['key']}" for p in bar["system"]["problems"]}
    over = [ref for ref, key in refs.items() if key in held - present]
    if not over:
        return
    async with db.write() as c:
        for ref in over:
            await c.execute(
                "DELETE FROM ui_acks WHERE owner_id=? AND kind=? AND ref=?", (owner, DISMISS, ref)
            )


async def episodes_loop(db: Database, app_state: Any, owner: str, every_s: float = 60.0) -> None:
    while True:
        await asyncio.sleep(every_s)
        try:
            await forget_recovered(db, app_state, owner)
            alive.beat()
        except Exception:  # the next pass tries again
            log.exception("needs-you episode sweep failed")


async def _earlier(
    db: Database, now: datetime, zone: ZoneInfo, done_today: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    items = [
        {
            "kind": "directive",
            "text": f"Project done: {d['title']}",
            "at": d["at"],
            "href": "/dashboard/work",
        }
        for d in done_today
    ]
    start = _today_start(now, zone)
    for r in await db.fetchall(
        "SELECT m.created_at, m.body FROM messages m JOIN rooms r ON r.id=m.room_id WHERE r.name='#brain-updates'"
        " AND m.sender_id='librarian' AND m.created_at >= ? ORDER BY m.seq DESC LIMIT 3",
        (start,),
    ):
        items.append(
            {
                "kind": "librarian",
                "text": "Librarian: " + _text(r["body"], 110),
                "at": r["created_at"],
                "href": "/dashboard/brain",
            }
        )
    for r in await db.fetchall(
        "SELECT t.updated_at, m.body, m.data, t.assignee_id FROM tasks t JOIN messages m ON m.id=t.message_id"
        " WHERE t.state='completed' AND t.team_id IS NOT NULL AND t.updated_at >= ? ORDER BY t.updated_at DESC LIMIT 5",
        (start,),
    ):
        from hub.dashboard.router import _task_title

        if not is_test(r["assignee_id"]):
            items.append(
                {
                    "kind": "task",
                    "text": "Task done: " + _text(_task_title(r["body"], r["data"]), 100),
                    "at": r["updated_at"],
                    "href": "/dashboard/work",
                }
            )
    items.sort(key=lambda i: i["at"] or "", reverse=True)
    return items[:3]


# ---------------------------------------------------------------------------------------------- actions
def _until(kind: str, now: datetime, zone: ZoneInfo) -> datetime:
    local = now.astimezone(zone)
    if kind == "tonight":
        t = local.replace(hour=18, minute=0, second=0, microsecond=0)
        return t if t > local + timedelta(minutes=30) else local + timedelta(hours=3)
    if kind == "tomorrow":
        return (local + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    if kind == "1h":
        return now + timedelta(hours=1)
    if kind == "morning":  # tomorrow 9:00
        return (local + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    if kind == "nextweek":  # next Monday 9:00
        monday = local + timedelta(days=7 - local.weekday())
        return monday.replace(hour=9, minute=0, second=0, microsecond=0)
    raise HubError(422, "until must be 1h, tonight, tomorrow, morning or nextweek")


def _check_key(key: str) -> None:
    if not (
        re.fullmatch(
            r"(agent:[A-Za-z0-9._-]{1,64}|(ops|ask|task):[A-Za-z0-9]{10,40}|paused|oauth|dod|ring|directive[A-Za-z0-9:._-]{0,64}|health:[a-z0-9-]{1,40})",
            key or "",
        )
    ):
        raise HubError(422, "unknown item key")


async def _put(db: Database, ctx: AuthContext, kind: str, key: str, at: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO ui_acks(owner_id, kind, ref, acked_at) VALUES (?,?,?,?)"
            " ON CONFLICT(owner_id, kind, ref) DO UPDATE SET acked_at=excluded.acked_at",
            (ctx.agent_id, kind, key, at),
        )
        await audit(c, ctx.agent_id, f"home.{kind}", key, {"until": at} if kind == SNOOZE else None)


async def snooze(
    db: Database,
    ctx: AuthContext,
    key: str,
    until: str,
    now: datetime | None = None,
    app_state: Any = None,
) -> str:
    if ctx.tier != "owner":
        raise HubError(403, "only the owner can snooze items")
    _check_key(key)
    when = _iso(
        _until(until, now or datetime.now(UTC), _zone(app_state) if app_state else ZoneInfo("UTC"))
    )
    await _put(db, ctx, SNOOZE, key, when)
    return when


async def done(
    db: Database, ctx: AuthContext, key: str, now: datetime | None = None, shown: dict[str, Any] | None = None
) -> None:  # fmt: skip
    """Dismiss: hide the item until something new happens on it, and mark that agent's DMs read (the owner's cursor only). An `ops:` key marks that one
    notice seen; an agent's card never does. `shown` = the card as the page showed it: nothing newer than that is touched."""
    if ctx.tier != "owner":
        raise HubError(403, "only the owner can mark items done")
    _check_key(key)
    stamp = (shown or {}).get("latest_at") or _iso(now or datetime.now(UTC))
    top = shown.get("dm_top", 0) if shown else 2**62
    owner = ctx.agent_id
    marks = shown.get("marks") if shown else None
    if marks is None:  # no page behind this call: dismiss the item as it is now
        g = await _gather(db, owner, now or datetime.now(UTC))
        marks = next((c["marks"] for c in g["agents"] + g["standalone"] if c["key"] == key), [])
    async with db.write() as c:
        for part, mark in marks:
            await c.execute(
                "INSERT INTO ui_acks(owner_id, kind, ref, acked_at) VALUES (?,?,?,?)"
                " ON CONFLICT(owner_id, kind, ref) DO UPDATE SET acked_at=excluded.acked_at",
                (owner, DISMISS, f"{key}\x1f{part}", mark),
            )
    await _put(db, ctx, DONE, key, stamp)  # the audit line, as before
    if key.startswith("agent:"):
        agent = key[6:]
        rows = await db.fetchall(
            "SELECT mb.room_id AS room, MAX(m.seq) AS top FROM members mb JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
            " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.seq <= ? AND m.sender_id=? WHERE mb.agent_id=? GROUP BY mb.room_id",
            (top, agent, owner),
        )
        async with db.write() as c:
            for r in rows:
                await c.execute(
                    "UPDATE members SET last_read_seq = MAX(last_read_seq, ?) WHERE room_id=? AND agent_id=?",
                    (r["top"], r["room"], owner),
                )
    elif key.startswith("ops:"):
        await _put(db, ctx, "ops_alert", key[4:], stamp)

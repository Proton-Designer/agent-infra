"""Does what an agent runs reach the ledger? Its hook says with every report how many results it saw, how many the hub took and how
many wait; the last word of each agent is kept in hub_state. Three things are told to the team's lead, once per case (the same one
again only after a day without it, and all of them in one message an hour at most):
  lost     the hook saw more results than were taken or wait: a run that happened can be missing from the ledger
  failing  the hook says for longer than FAILING_S that a part of it fails
  silent   an agent that reported before ran a command (a commit the git hook reported, a finished agent-job on this host) and
           GRACE_S later its recorder still said nothing. An agent that only reads runs no command, and is never told about."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import aiosqlite

from hub.db.conn import Database
from hub.messages import system_posts
from hub.teams import waitmetrics

log = logging.getLogger("hub.recorder")
KEY = "recorder:"
GRACE_S = 3600
SURE_S = 900  # longer than one command in the foreground may take (10 minutes)
HOOKED = (
    "claude_code",
    "subagent",
    "sdk_worker",
)  # the kinds whose sessions can carry the plugin's hooks
FAILING_S = 600
CLOCKS_S = 120  # rows of a hook that sends no report of its own carry its machine's clock
QUIET_S = 86400  # none of it for this long: the next one is a new case
TELL_S = 3600  # a fault of a whole machine reaches every member's hook: one message to a lead in this time, about all of them
TELL_MAX = 10  # of them in one message, the others in the next
TOLD = "recorder-told:"  # per lead: when
_STEP = re.compile(r"\b[a-z]{2,12}: [A-Z][A-Za-z]{2,40}\b")  # as the hook says it: "write: OSError"
STUCK = "the same results wait again and again"
KEEP_DAYS = 14  # as the ledger
JOBS_TAIL = 256 * 1024


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ago(at: datetime, stamp: str) -> float:
    """Seconds from `stamp` to `at`; endless when there is none."""
    return (at - datetime.fromisoformat(stamp)).total_seconds() if stamp else float("inf")


def _number(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 2**53 else 0


async def put(c: aiosqlite.Connection, agent_id: str, report: dict[str, Any], at: datetime) -> None:
    """Keep the hook's word, inside the transaction that keeps its rows."""
    async with c.execute("SELECT value FROM hub_state WHERE key=?", (KEY + agent_id,)) as cur:
        row = await cur.fetchone()
    old: dict[str, Any] = json.loads(row["value"]) if row else {}
    now = _iso(at)
    new = {**old, "at": now, "version": str(report.get("version") or "")[:20]}
    if (
        "seen" in report or not old
    ):  # a hook that cannot read its own counters sends none: the last ones stand
        new.update({k: _number(report.get(k)) for k in ("seen", "accepted", "waiting")})
        new["lost"] = max(0, new["seen"] - new["accepted"] - new["waiting"])
    if new.get("lost", 0) > old.get("lost", 0):
        if _ago(at, old.get("lost_at", "")) > QUIET_S:
            new["lost_told"] = False
        new["lost_at"] = now
    stuck = str(report.get("oldest") or "")[:40]
    trouble = str(report.get("trouble") or "")
    if trouble:  # the lead reads it in the hub's own message: only the step and the error, no text of the sender's
        trouble = "; ".join(_STEP.findall(trouble)[:6]) or "an error it does not name"
    if not stuck or stuck != old.get("oldest"):
        new.update(oldest=stuck, oldest_since=now)
        if new.get("trouble") == STUCK:  # it went through after all: an answer had been lost
            new.update(trouble="", trouble_at="")
    elif not trouble:
        # the oldest row stays in front although reports arrive: what the hub took does not leave the machine, or nothing is sent
        trouble = STUCK
    if trouble:
        quiet = _ago(at, old.get("trouble_at", ""))
        if quiet > QUIET_S:
            new["trouble_told"] = False
        if trouble == STUCK:
            new["trouble_since"] = new.get("oldest_since") or now
        elif quiet > GRACE_S:
            new["trouble_since"] = now
        new.update(trouble=trouble, trouble_at=now)
    await _save(c, agent_id, new, now)


async def _save(c: aiosqlite.Connection, agent_id: str, held: dict[str, Any], now: str) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (KEY + agent_id, json.dumps(held), now),
    )


async def _all(db: Database) -> dict[str, dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT key, value FROM hub_state WHERE key >= ? AND key < ? ORDER BY key",
        (KEY, KEY[:-1] + ";"),
    )
    return {r["key"].removeprefix(KEY): json.loads(r["value"]) for r in rows}


async def last_word(db: Database, agent_id: str) -> str:
    """When this agent's hooks last reported anything; "" = never (while the ledger remembers)."""
    held = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY + agent_id,))
    row = await db.fetchone("SELECT MAX(at) AS at FROM evidence WHERE agent_id=?", (agent_id,))
    return max(
        json.loads(held["value"]).get("at", "") if held else "", (row["at"] if row else "") or ""
    )


async def silence(db: Database, agent_id: str, since: str) -> str:
    """What PROVES that the ledger can lack something this agent ran since `since`, or "". No report is no proof: a recorder speaks
    only when a command has run. Proof is an agent whose kind has no hooks at all, results the recorder itself lost or could not
    write, or a command that is known from elsewhere (a commit, an agent-job) and that it never reported."""
    at = datetime.now(UTC)
    last = await last_word(db, agent_id)
    if not last:
        row = await db.fetchone("SELECT kind FROM agents WHERE id=?", (agent_id,))
        if row is None or row["kind"] not in HOOKED:
            return "this agent has no recorder (only Claude Code sessions have the hub's hooks)"
    held = (await _all(db)).get(agent_id, {})
    if held.get("lost") and _ago(at, held.get("lost_at", "")) < QUIET_S:
        return f"its recorder lost {held['lost']} result(s)"
    if held.get("trouble") and held.get("trouble_at", "") >= max(since, last):
        return f"its recorder fails ({held['trouble']})"
    ran_at = (await _ran_something(db, since)).get(agent_id, "")
    # not one of just now: a commit made in the same breath as the verdict must not switch the check off
    if ran_at and _ago(at, ran_at) > SURE_S and _ago(at, last) > _ago(at, ran_at) + CLOCKS_S:
        said = f"has been silent since {last[:16].replace('T', ' ')} UTC" if last else "never spoke"
        return f"its recorder {said}, and it ran something after that"
    return ""


async def overview(db: Database) -> list[dict[str, Any]]:
    """For the owner: each agent's recorder as it last reported."""
    keys = ("at", "version", "seen", "accepted", "waiting", "lost")
    return [
        {"agent": agent, **{k: held.get(k) for k in keys}}
        for agent, held in (await _all(db)).items()
    ]


class News(NamedTuple):
    agent: str
    case: str
    text: str
    mark: dict[str, Any]  # what says that it was told
    judged: dict[str, Any]  # what was held of the agent when this was judged


# what a News rests on: said by another pass meanwhile, or more was lost, and it is not said (the next pass looks again)
JUDGED = ("lost", "lost_told", "trouble_since", "trouble_told", "silent_told", "silent_at")


def _jobs(path: Path) -> dict[str, str]:
    """{agent: when its last agent-job on this host ended}, from the end of agent-job's own history. Not one that no session ran
    (`session` false): there is no recorder that could have told of it, so it says nothing about the agent's."""
    out: dict[str, float] = {}
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - JOBS_TAIL))
            lines = f.read().decode(errors="replace").split("\n")
    except OSError:
        return {}
    for line in lines:
        try:
            e = json.loads(line)
            if e.get("session") is False:
                continue
            out[str(e["who"])] = max(out.get(str(e["who"]), 0.0), float(e["ended"]))
        except (ValueError, KeyError, TypeError):
            continue  # the first line is mostly half a line
    return {who: _iso(datetime.fromtimestamp(t, UTC)) for who, t in out.items()}


async def _ran_something(db: Database, since: str) -> dict[str, str]:
    """{agent: when it last ran a command for certain}, by what does not come from its recorder."""
    out = await asyncio.to_thread(_jobs, waitmetrics.waits_path())
    for r in await db.fetchall(
        "SELECT agent_id, MAX(at) AS at FROM (SELECT agent_id, at FROM commit_agents WHERE at > :s"
        " UNION ALL SELECT agent_id, updated_at FROM card_branches WHERE updated_at > :s"
        " AND branch NOT GLOB 'unlinked-*') GROUP BY agent_id",  # that one the hub wrote itself, for a commit of some time ago
        {"s": since},
    ):
        out[r["agent_id"]] = max(out.get(r["agent_id"], ""), r["at"])
    return {agent: at for agent, at in out.items() if at > since}


async def sweep(db: Database, state: Any, at: datetime | None = None) -> list[str]:
    """Tell the leads what is new. Returns the agents told about."""
    at = at or datetime.now(UTC)
    now, held = _iso(at), await _all(db)
    news: list[News] = []
    for agent, h in held.items():
        if h.get("lost") and not h.get("lost_told"):
            text = (
                f"{agent}: {h['lost']} result(s) of commands it ran are missing from the ledger (its hook saw {h['seen']}). "
                "A test run that is not on record there may still have happened."
            )
            news.append(News(agent, "lost", text, {"lost_told": True}, h))
        since, last = h.get("trouble_since", ""), h.get("trouble_at", "")
        if last and not h.get("trouble_told") and _ago(at, since) - _ago(at, last) >= FAILING_S:
            text = f"{agent}: the hook that records what it runs keeps failing ({h['trouble']}). Its test runs may be missing from the ledger."
            news.append(News(agent, "failing", text, {"trouble_told": True}, h))
    for agent, ran_at in (await _ran_something(db, _iso(at - timedelta(days=1)))).items():
        if _ago(at, ran_at) < GRACE_S or not (last := await last_word(db, agent)):
            continue
        if _ago(at, last) < _ago(at, ran_at) + CLOCKS_S:
            continue
        h = held.get(agent, {})
        if h.get("silent_told") == last or _ago(at, h.get("silent_at", "")) < QUIET_S:
            continue
        text = (
            f"{agent}: it ran a command {int(_ago(at, ran_at) // 60)} minutes ago, and its recorder has said nothing since "
            f"{last[:16].replace('T', ' ')} UTC. Its test runs are not on record: reload the plugin or restart its session."
        )
        news.append(News(agent, "silent", text, {"silent_told": last, "silent_at": now}, h))
    told = await _tell(db, state, news, at)
    old = (KEY, KEY[:-1] + ";", _iso(at - timedelta(days=KEEP_DAYS)))
    if await db.fetchone(
        "SELECT 1 FROM hub_state WHERE key >= ? AND key < ? AND updated_at < ?", old
    ):
        async with db.write() as c:
            await c.execute(
                "DELETE FROM hub_state WHERE key >= ? AND key < ? AND updated_at < ?", old
            )
    return told


async def _held(c: Any, key: str) -> str:
    async with c.execute("SELECT value FROM hub_state WHERE key=?", (key,)) as cur:
        row = await cur.fetchone()
    return row["value"] if row else ""


async def _tell(db: Database, state: Any, news: list[News], at: datetime) -> list[str]:
    """One DM to each lead about its team's agents, and the marks that it was said, in one transaction, which also asks whether
    what was judged still stands. A lead that heard of others within TELL_S hears of these later. Returns the agents told about."""
    now, leads = _iso(at), {n.agent: "" for n in news}
    for agent in leads:
        lead = await db.fetchone(
            "SELECT t.lead_agent_id AS id FROM team_members m JOIN teams t ON t.id=m.team_id WHERE m.agent_id=?"
            " AND m.removed_at IS NULL AND t.status IN ('running','paused') AND t.lead_agent_id IS NOT NULL LIMIT 1",
            (agent,),
        )
        leads[agent] = lead["id"] if lead else ""
    told: list[str] = []
    for lead in dict.fromkeys(leads.values()):
        mine = [n for n in news if leads[n.agent] == lead]
        room = seq = None
        async with db.write() as c:
            if lead:
                heard = await _held(c, TOLD + lead)
                if heard and 0 <= _ago(at, heard) < TELL_S:
                    continue
            kept = {n.agent: json.loads(await _held(c, KEY + n.agent) or "{}") for n in mine}
            mine = [n for n in mine if all(kept[n.agent].get(k) == n.judged.get(k) for k in JUDGED)]
            if not mine:
                continue
            mine = mine[:TELL_MAX] if lead else mine
            for n in mine:
                log.warning("recorder", extra={"agent": n.agent, "case": n.case, "told": lead})
                kept[n.agent] |= n.mark
                await _save(c, n.agent, kept[n.agent], now)
            if lead:
                data = {"kind": "recorder", "agents": [n.agent for n in mine], "cases": [n.case for n in mine]}  # fmt: skip
                text = "\n".join(n.text for n in mine)
                room, seq = await system_posts.insert_agent(c, lead, text, data)
                await c.execute(
                    "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (TOLD + lead, now, now),
                )
                told += dict.fromkeys(n.agent for n in mine)
        notifier = getattr(state, "notifier", None)
        if notifier is not None and seq is not None and lead:
            await notifier.publish(room, seq, [lead])
    return told

"""CHAT-TIES (item 32 D): a chat behind a shared connector is recognised without passing its name.

ChatGPT and the Claude app send a session field with every call. Only a SHA-256 of (connector id + field value) is kept, never the
value. It SELECTS one of that connector's own chat names, as `persona` does: it is no identity of its own and gives no right the
connector does not have.

HUB_CHAT_TIES, per app: off | watch (note only, nobody's answer changes) | on (a call that names nobody, whose id belongs to
exactly one living name of that connector, is made as that name). Unset means watch. Claude's field is documented nowhere: were it
one per account, every chat of the account would become the first one that has a name, and read its mail. So `on` waits for proof
from the counts: `python -m hub.agents.chat_ties`.

An id seen with two names is `mixed`: it recognises nobody, for good. Any other id goes after 30 days unseen. A connector that is
given another id (`hub agent set-id`) starts over: the old hashes match nothing."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from hub import clockguard
from hub.agents import personas
from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.console import timefmt
from hub.db.conn import Database
from hub.db.util import now

log = logging.getLogger("hub.mcp")

OFF, WATCH, ON = "off", "watch", "on"
# the `_meta` key each app was seen to send (hub_state `chat_fields`). Headers are not read: one could be per account
FIELDS = {"chatgpt": "openai/session", "claude_app": "com.anthropic/session"}
LONGEST = 512  # a longer value is no session id: ignored
KEEP_S = 30 * 86400
MOST_PER_DOOR = 5000  # a caller chooses the value: one connector cannot grow the table without end
KEY = "chat_ties"  # hub_state: the counts that no row holds
BY_ID, BY_NAME = "recognised by this conversation", "named by you"

_modes: dict[str, str] = dict.fromkeys(FIELDS, WATCH)
# the hash of the call that names nobody, for the request `register_self` makes inside it (personas_requests.ask)
current: ContextVar[str | None] = ContextVar("hub_chat_tie", default=None)


def configure(setting: str) -> None:
    """ "chatgpt=watch,claude_app=on". An app not named is watched; a value that is none of the three is off, so a typo never
    switches recognising on."""
    _modes.clear()
    _modes.update(dict.fromkeys(FIELDS, WATCH))
    for part in setting.split(","):
        kind, _, mode = (x.strip().lower() for x in part.partition("="))
        if kind in FIELDS:
            _modes[kind] = mode if mode in (OFF, WATCH, ON) else OFF
        if part.strip() and (kind not in FIELDS or mode not in (OFF, WATCH, ON)):
            log.warning("HUB_CHAT_TIES: not understood", extra={"part": part.strip()[:60]})


@dataclass(frozen=True)
class Tie:
    """One call of an app that is watched or recognised, through a shared connector."""

    door_id: str
    kind: str
    mode: str
    key: str | None  # the hash; None when the call carried no usable value


def of(door: AuthContext, meta: Mapping[str, Any] | None) -> Tie | None:
    """The caller has checked that `door` is a shared connection. None where nothing is to be noted or recognised."""
    mode = _modes.get(door.kind, OFF)
    if not personas.ON or mode == OFF:
        return None
    value = (meta or {}).get(FIELDS[door.kind])
    key = None
    if isinstance(value, str) and 0 < len(value) <= LONGEST:
        key = hashlib.sha256(
            f"{door.agent_id}\x00{value}".encode("utf-8", "surrogatepass")
        ).hexdigest()
    return Tie(door.agent_id, door.kind, mode, key)


async def recognise(db: Database, door: AuthContext, tie: Tie) -> AuthContext | None:
    """Who a call that names nobody is: the one living name of THIS connector its id was seen with, through the same
    `personas.resolve` as a passed name. None = answered as today."""
    if tie.mode != ON or not tie.key:
        return None
    row = await db.fetchone(
        "SELECT agent_id FROM chat_ties WHERE hash=? AND door_id=? AND mixed=0 AND last_seen>?",
        (tie.key, door.agent_id, in_seconds(-KEEP_S)),
    )
    if row is None or row["agent_id"] in (None, door.agent_id):
        return None
    try:
        return await personas.resolve(db, door, row["agent_id"])
    except personas.PersonaError:  # ended, revoked, refused, or moved to an address of its own
        return None


async def _seen(
    c: Any, door_id: str, kind: str, key: str, name: str | None, calls: int, held: bool
) -> None:
    """`held`: the clock jumped (hub/clockguard.py): nothing goes by its age, and an old row stays old, recognising nobody."""
    ts = now()
    async with c.execute(
        "SELECT agent_id, mixed, last_seen FROM chat_ties WHERE hash=?", (key,)
    ) as cur:
        row = await cur.fetchone()
    old = row is not None and not row["mixed"] and row["last_seen"] <= in_seconds(-KEEP_S)
    if old and not held:
        await c.execute("DELETE FROM chat_ties WHERE hash=?", (key,))  # forgotten: it starts over
        row = None
    if row is None:
        if not held:
            await c.execute(
                "DELETE FROM chat_ties WHERE mixed=0 AND last_seen<=?", (in_seconds(-KEEP_S),)
            )
        async with c.execute(
            "SELECT COUNT(*) AS n FROM chat_ties WHERE door_id=?", (door_id,)
        ) as cur:
            there = await cur.fetchone()
        if there["n"] < MOST_PER_DOOR:
            await c.execute(
                "INSERT INTO chat_ties(hash, door_id, kind, agent_id, first_seen, last_seen, calls, mixed)"
                " VALUES (?,?,?,?,?,?,?,0)",
                (key, door_id, kind, name, ts, ts, calls),
            )
        return
    two = bool(name and row["agent_id"] and name != row["agent_id"])
    await c.execute(
        "UPDATE chat_ties SET agent_id=COALESCE(agent_id, ?), mixed=MAX(mixed, ?), last_seen=?, calls=calls+? WHERE hash=?",
        (name, int(two), row["last_seen"] if old else ts, calls, key),
    )


async def note(db: Database, tie: Tie, name: str | None = None, recognised: bool = False) -> None:
    """One call that was answered. `name`: the name the chat itself passed, None when it passed none."""
    held = await clockguard.holds()  # outside the write: it may write itself
    async with db.write() as c:
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (KEY,)) as cur:
            got = await cur.fetchone()
        record = json.loads(got["value"]) if got else {"since": now(), "kinds": {}}
        mine = record["kinds"].setdefault(
            tie.kind, {"with": 0, "without": 0, "would": 0, "recognised": 0}
        )
        mine["with" if tie.key else "without"] += 1
        if tie.key:
            if recognised:
                mine["recognised"] += 1
            elif name is None:
                async with c.execute(
                    "SELECT 1 FROM chat_ties WHERE hash=? AND agent_id IS NOT NULL AND mixed=0 AND last_seen>?",
                    (tie.key, in_seconds(-KEEP_S)),
                ) as cur:
                    mine["would"] += int(await cur.fetchone() is not None)
            await _seen(c, tie.door_id, tie.kind, tie.key, name, 1, held)
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'chat-ties') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (KEY, json.dumps(record, sort_keys=True), now()),
        )


async def bind(db: Database, door_id: str, key: str, name: str) -> None:
    """The owner said yes to a name asked for in this conversation: the id carries it (a second name makes it mixed)."""
    held = await clockguard.holds()
    async with db.write() as c:
        async with c.execute("SELECT kind FROM agents WHERE id=?", (door_id,)) as cur:
            door = await cur.fetchone()
        if door is not None:
            await _seen(c, door_id, door["kind"], key, name, 0, held)


def report(db: sqlite3.Connection) -> str:
    """The counts the owner's lead reads before an app is switched `on`. Counts only: no hash, no name."""
    got = db.execute("SELECT value FROM hub_state WHERE key=?", (KEY,)).fetchone()
    record = json.loads(got[0]) if got else {"since": None, "kinds": {}}
    one = lambda sql, kind: db.execute(sql, (kind,)).fetchone()[0] or 0  # noqa: E731
    since = timefmt.w12(record["since"]) if record["since"] else "nothing yet"
    out = [f"Counted since {since} (ids unseen for 30 days are gone)."]
    for kind in FIELDS:
        n = record["kinds"].get(kind, {"with": 0, "without": 0, "would": 0, "recognised": 0})
        ids = one("SELECT COUNT(*) FROM chat_ties WHERE kind=?", kind)
        mixed = one("SELECT COUNT(*) FROM chat_ties WHERE kind=? AND mixed=1", kind)
        many = one(
            "SELECT COUNT(*) FROM (SELECT 1 FROM chat_ties WHERE kind=? AND mixed=0 AND agent_id IS NOT NULL"
            " GROUP BY door_id, agent_id HAVING COUNT(*)>1)",
            kind,
        )
        apart = one(
            "SELECT COUNT(*) FROM (SELECT 1 FROM chat_ties WHERE kind=? AND mixed=0 AND agent_id IS NOT NULL"
            " GROUP BY door_id HAVING COUNT(DISTINCT agent_id)>1)",
            kind,
        )
        longest = one(
            "SELECT MAX(julianday(last_seen)-julianday(first_seen))*24*60 FROM chat_ties WHERE kind=?",
            kind,
        )
        out.append(
            f"{kind}: {n['with']} calls with the field, {n['without']} without; {ids} different ids, {mixed} seen with two names;"
            f" {many} names seen with more than one id; {apart} connections with two names on different ids;"
            f" {n['would']} unnamed calls would have been recognised, {n['recognised']} were;"
            f" longest one id seen: {int(longest // 60)} h {int(longest % 60)} min."
        )
    return "\n".join(out)


def main() -> int:
    from hub.config import get_settings  # here: a reading command, not a part of the hub's start

    path = sys.argv[1] if len(sys.argv) > 1 else str(get_settings().db_path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        print(report(db))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

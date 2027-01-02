"""What came from outside never counts as Ayman's word, however it is passed on; and a few acts need his own tap.

Marks. `sweep` reads every new message and marks the ones that carry outside words (outside_marks.why):
  external_tier    its sender is an external identity
  item             data.item_id names a thing on the board that came from outside
  declared         its sender says so (data.outside)
  reply_to_marked  it answers or forwards a marked message
  copied           it repeats 8 or more consecutive words of a marked message of the last 7 days, or carries the same file
The owner's own messages are never marked; what he quoted in them is not his word either (`owner_words`).

What this does not catch: a full paraphrase with no link to the marked message, and a relay of fewer than 8 words. An agent that
passes one on is stopped by the two other controls: it is not in the speakers list, and the acts in ACTS need a tap.

Taps. No message answers one, whatever it says: only `answer_tap` does, called with the owner's own session. A question and its
answer are kept for 30 days.

Mode: hub_state `trust_mode` off|shadow|on. off: nothing runs. shadow: messages are marked and counted, no answer changes.
Audit rows and logs carry ids, never a word of a message or a subject."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from weakref import WeakKeyDictionary

import aiosqlite

from hub import alive, clockguard
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.db.util import now as utc_now
from hub.facts import words
from hub.invisible import is_invisible
from hub.items.store import iso, when
from hub.messages.envelope import OWNER_ID
from hub.messages.forward import LABEL
from hub.rooms.errors import HubError

log = logging.getLogger("hub.trust")

MODE_KEY, CURSOR_KEY, SPEAKERS_KEY = "trust_mode", "trust_cursor", "facts_speakers"
MODES = ("off", "shadow", "on")
RUN = 8  # consecutive words in common that make a copy
COPY_DAYS = 7
BATCH = 200  # messages judged in one transaction
MAX_RUNS = 1_000_000  # about 120 MB: only a flood gets there
MONEY, PERMISSION, ACCOUNT, IDENTITY, ROUTING, END_VENTURE = (
    "money", "permission", "account", "identity", "routing", "end_venture",
)  # fmt: skip
ACTS = frozenset({MONEY, PERMISSION, ACCOUNT, IDENTITY, ROUTING, END_VENTURE})
TAP_HOURS, MAX_SUBJECT, TAP_KEEP_DAYS = 24, 300, 30

owner_words = words.own_words  # his message without what he quoted or pasted

_FILES = "(SELECT group_concat(name, ' ') FROM attachments WHERE message_id=m.id)"
_IS_OWNER = f"(m.sender_id = '{OWNER_ID}' AND a.kind = 'human')"
# the message and everything it answers or forwards, up to the first message of the owner on each line
_ABOVE = f"""
WITH RECURSIVE up(id) AS (
  SELECT ?
  UNION
  SELECT p.value FROM up JOIN messages m ON m.id = up.id JOIN agents a ON a.id = m.sender_id,
    json_each(json_array(m.caused_by, m.thread_root)) p
  WHERE p.value IS NOT NULL AND NOT {_IS_OWNER}
)
SELECT m.id, m.data, a.trust_tier, k.message_id IS NOT NULL AS marked, {_IS_OWNER} AS owner
FROM up JOIN messages m ON m.id = up.id JOIN agents a ON a.id = m.sender_id
LEFT JOIN outside_marks k ON k.message_id = m.id
"""


async def _one(c: aiosqlite.Connection, sql: str, args: tuple[Any, ...] = ()) -> Any:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone()


async def _put(c: aiosqlite.Connection, key: str, value: str, at: str, by: str = "trust") -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,"
        " updated_by=excluded.updated_by",
        (key, value, at, by),
    )


_STATE = "SELECT value FROM hub_state WHERE key=?"


def _as_mode(row: Any) -> str:
    return row["value"] if row and row["value"] in MODES else "off"


async def mode(db: Database) -> str:
    return _as_mode(await db.fetchone(_STATE, (MODE_KEY,)))


def is_owner(ctx: AuthContext) -> bool:
    """Ayman himself: his own session or token. Not an agent with admin rights, not one that acts through a connector."""
    return (
        ctx.agent_id == OWNER_ID
        and ctx.tier == "owner"
        and ctx.kind == "human"
        and ctx.door_id is None
    )


async def refuse(db: Database, ctx: AuthContext, action: str, target: str | None = None) -> None:
    async with db.write() as c:
        await audit(c, ctx.agent_id, action, target, {"reason": "owner only"}, ok=False)
    raise HubError(403, "only ayman can do this")


# ---------------------------------------------------------------- the same words again
_FORWARDED = re.compile(re.escape(LABEL).replace(re.escape("{to}"), r"\S+"))
_URL = re.compile(r"https?://\S+")
_WORD = re.compile(r"[^\W_]+")


def _tokens(text: str) -> list[str]:
    """Words as they are compared: no case, punctuation, invisible characters or forwarding label. A link is one word."""
    if not text.isascii():
        text = "".join(
            " " if ch in "\u2028\u2029" else ch
            for ch in unicodedata.normalize("NFKC", text)
            if ch in "\u2028\u2029" or not is_invisible(ch)
        )
    text = _URL.sub(" link ", _FORWARDED.sub(" ", text))
    return _WORD.findall(re.sub("['’‘]", "", text).casefold())


def _walk(data: Any) -> Iterator[tuple[str | None, Any]]:
    """Every value in the data with its key, in order. No recursion: a message nested very deep must not stop the sweep."""
    left: list[tuple[str | None, Any]] = [(None, data)]
    while left:
        key, value = left.pop()
        yield key, value
        if isinstance(value, dict):
            left.extend(reversed(value.items()))
        elif isinstance(value, list):
            left.extend((None, v) for v in reversed(value))


def _data(raw: str | None) -> dict[str, Any]:
    data = json.loads(raw) if raw else {}
    return data if isinstance(data, dict) else {}


def _runs(body: str, data: dict[str, Any], files: str | None) -> set[int]:
    """Every run of RUN words as a number, also one that is spread over the body, the values of the data and the names of the
    files, and one in a key. Python salts these per process, so they mean nothing outside it."""
    out: set[int] = set()
    values = [v for _, v in _walk(data) if isinstance(v, str)]
    for text in ("\n".join((body, *values, files or "")), *(k for k, _ in _walk(data) if k)):
        w = _tokens(text)
        out.update(hash(tuple(w[i : i + RUN])) for i in range(len(w) - RUN + 1))
    return out


class _Copies:
    """The runs of the marked messages of the last days: run -> when it was last said. In memory only."""

    def __init__(self) -> None:
        self.said: dict[int, str] = {}
        self.ready = False
        self.lost = ""  # the newest thing dropped because it was too much

    def add(self, runs: set[int], at: str) -> None:
        for r in runs:
            self.said[r] = max(self.said.pop(r, ""), at)  # last again: the oldest are at the front
        if len(self.said) > MAX_RUNS:
            log.warning("trust: too many marked words to compare with; the oldest are dropped")
            for r in list(self.said)[: len(self.said) - MAX_RUNS]:
                self.lost = max(self.lost, self.said.pop(r))

    def repeats(self, runs: set[int], since: str) -> bool:
        return any(self.said.get(r, "") >= since for r in runs)

    def forget(self, before: str) -> None:
        self.said = {r: at for r, at in self.said.items() if at >= before}


_COPIES: WeakKeyDictionary[aiosqlite.Connection, _Copies] = WeakKeyDictionary()


def _week_before(at: str) -> str:
    return iso((when(at) or datetime.now(UTC)) - timedelta(days=COPY_DAYS))


async def _copies(c: aiosqlite.Connection, first: str) -> _Copies:
    """Built once per process from the marks, for messages from `first` on."""
    copies = _COPIES.setdefault(c, _Copies())
    if not copies.ready:
        async with c.execute(
            f"SELECT m.body, m.data, m.created_at, {_FILES} AS files FROM outside_marks k JOIN messages m ON m.id=k.message_id"
            " WHERE m.created_at >= ? ORDER BY m.seq",
            (_week_before(first),),
        ) as cur:
            async for r in cur:
                copies.add(_runs(r["body"], _data(r["data"]), r["files"]), r["created_at"])
        copies.ready = True
    return copies


# ---------------------------------------------------------------- marks
async def _from_outside(c: aiosqlite.Connection, r: Any) -> str | None:
    """What the message itself says about where it comes from."""
    if r["trust_tier"] == "external":
        return "external_tier"
    data = _data(r["data"])
    for item_id in [v for k, v in _walk(data) if k == "item_id" and v is not None]:
        item = await _one(c, "SELECT outside FROM items WHERE id=?", (str(item_id),))
        # an id the board no longer has (merged, purged) or never had: nothing says it is from inside
        if item is None or item["outside"]:
            return "item"
    return "declared" if data.get("outside") else None


async def _why(c: aiosqlite.Connection, message_id: str) -> str | None:
    """Every reason but words that are `copied`. Reads the messages above it too, so one from before the first sweep counts as well."""
    async with c.execute(_ABOVE, (message_id,)) as cur:
        rows = [r for r in await cur.fetchall() if not r["owner"]]
    me = next((r for r in rows if r["id"] == message_id), None)
    if me is None:
        return None
    if why := await _from_outside(c, me):
        return why
    for r in rows:
        if r is not me and (r["marked"] or await _from_outside(c, r)):
            return "reply_to_marked"
    same_file = await _one(
        c,
        "SELECT 1 FROM attachments mine JOIN attachments a ON a.sha256=mine.sha256"
        " JOIN outside_marks k ON k.message_id=a.message_id WHERE mine.message_id=? AND a.message_id != ?",
        (message_id, message_id),
    )
    return "copied" if same_file else None


async def _advance(c: aiosqlite.Connection, at: str, upto: int | None = None) -> Counter[str]:
    """Judge the next messages after the cursor, in the order they were sent, at most BATCH (and none after `upto`).
    `seen` in the result = how many were read."""
    counts: Counter[str] = Counter()
    row = await _one(c, _STATE, (CURSOR_KEY,))
    if row is None:  # first run: old messages are not read
        newest = await _one(c, "SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        await _put(c, CURSOR_KEY, str(newest["s"]), at)
        return counts
    async with c.execute(
        f"SELECT m.seq, m.id, m.body, m.data, m.created_at, {_FILES} AS files, {_IS_OWNER} AS owner FROM messages m"
        " JOIN agents a ON a.id=m.sender_id WHERE m.seq > ? AND m.seq <= COALESCE(?, m.seq) ORDER BY m.seq LIMIT ?",
        (int(row["value"]), upto, BATCH),
    ) as cur:
        rows = list(await cur.fetchall())
    if not rows:
        return counts
    copies = await _copies(c, rows[0]["created_at"])
    for r in rows:
        counts["seen"] += 1
        if r["owner"]:
            continue
        runs = _runs(r["body"], _data(r["data"]), r["files"])
        why = await _why(c, r["id"])
        if why is None and copies.repeats(runs, _week_before(r["created_at"])):
            why = "copied"
        if why:
            await c.execute(
                "INSERT OR IGNORE INTO outside_marks(message_id, why, at) VALUES (?,?,?)",
                (r["id"], why, at),
            )
            copies.add(runs, r["created_at"])
            counts[why] += 1
    await _put(c, CURSOR_KEY, str(rows[-1]["seq"]), at)
    return counts


async def sweep(db: Database, now: datetime) -> dict[str, int]:
    """Mark what is new. Returns how many per reason."""
    if await mode(db) == "off":
        return {}
    total: Counter[str] = Counter()
    while True:
        async with db.write() as c:
            counts = await _advance(c, iso(now))
        total += counts
        if counts["seen"] < BATCH:
            break
    if not await clockguard.holds():
        async with db.write() as c:
            await purge_taps(c, now)
    if (copies := _COPIES.get(db.conn)) is not None:
        copies.forget(iso(now - timedelta(days=COPY_DAYS)))
    del total["seen"]
    if total:
        log.info("trust: marked %s", dict(total))
    return dict(total)


async def loop(db: Database, every_s: float = 20.0) -> None:
    while True:
        await asyncio.sleep(every_s)
        try:
            await sweep(db, datetime.now(UTC))
            alive.beat()
        except Exception:
            log.exception("trust sweep failed")


async def _judge(c: aiosqlite.Connection, message_id: str) -> bool:
    """Does it carry outside words? The sweep is brought up to it first, so there is no moment in which it is not judged yet."""
    m = await _one(
        c,
        f"SELECT m.seq, m.created_at, {_IS_OWNER} AS owner FROM messages m JOIN agents a ON a.id=m.sender_id WHERE m.id=?",
        (message_id,),
    )
    if m is None:
        return True  # nobody can vouch for a message that is not there
    if m["owner"]:
        return False
    row = await _one(c, _STATE, (CURSOR_KEY,))
    if row is None:
        return True  # no sweep has run: not judged yet is not his word
    if int(row["value"]) < m["seq"]:
        await _advance(c, m["created_at"], upto=m["seq"])
        row = await _one(c, _STATE, (CURSOR_KEY,))
        if int(row["value"]) < m["seq"]:
            return True  # too far behind to read it all here: not judged yet is not his word
    marked = await _one(c, "SELECT 1 FROM outside_marks WHERE message_id=?", (message_id,))
    if marked is not None or await _why(c, message_id) is not None:
        return True
    # words it would have been compared with were dropped: nobody can say it is no copy
    copies = _COPIES.get(c)
    return copies is not None and copies.lost >= _week_before(m["created_at"])


async def is_outside(c: aiosqlite.Connection, message_id: str) -> bool:
    """`c` is an open write transaction. Always False unless the mode is `on`."""
    return _as_mode(await _one(c, _STATE, (MODE_KEY,))) == "on" and await _judge(c, message_id)


async def mark(db: Database, message_id: str) -> dict[str, str] | None:
    r = await db.fetchone("SELECT why, at FROM outside_marks WHERE message_id=?", (message_id,))
    return {"why": r["why"], "at": r["at"]} if r else None


async def counts(db: Database) -> dict[str, int]:
    rows = await db.fetchall("SELECT why, COUNT(*) AS n FROM outside_marks GROUP BY why")
    return {r["why"]: r["n"] for r in rows}


# ---------------------------------------------------------------- who may pass on his words
# Standing assistants only (roadmap item 34). `lifecycle` alone does not tell: team members, services and connector doors are all
# "permanent". Left out by what they are, so nothing has to be pruned by hand: temporary agents (sessions, subagents), members of a team
# (they come and go with it), background services and the hosts' provisioners, and a connector's shared door, behind which any chat of
# that app speaks: the named chats behind it (personas) and a connector address of one agent's own (a slot) are what he picks.
_STANDING = (
    "a.revoked_at IS NULL AND a.lifecycle='permanent' AND a.trust_tier NOT IN ('external','owner')"
    " AND a.kind NOT IN ('human','system','sdk_worker','subagent')"
    " AND a.id != 'team-provisioner' AND a.id NOT LIKE 'team-provisioner-%'"
    " AND a.expires_at IS NULL"  # CHAT-NAMES: a name given "for now" is no standing assistant
    " AND NOT EXISTS (SELECT 1 FROM team_members m WHERE m.agent_id=a.id AND m.removed_at IS NULL)"
    " AND NOT EXISTS (SELECT 1 FROM personas k WHERE k.door_id=a.id)"
    " AND NOT EXISTS (SELECT 1 FROM oauth_grants g WHERE g.agent_id=a.id AND g.slot='')"
)


async def candidates(db: Database) -> list[str]:
    """Who is offered as a speaker: the standing assistants, and whoever is chosen now and still exists, so that he can take them off.
    Only what is offered: who may be saved, and what a speaker's word can do, is decided below as before."""
    rows = await db.fetchall(
        f"SELECT a.id FROM agents a WHERE ({_STANDING})"  # noqa: S608 (fixed text)
        " OR (a.revoked_at IS NULL AND a.id IN (SELECT value FROM json_each(?))) ORDER BY a.id",
        (json.dumps(await speakers(db)),),
    )
    return [r["id"] for r in rows]


def _ids(row: Any) -> list[str]:
    try:
        ids = json.loads(row["value"]) if row else []
    except ValueError:
        return []
    return [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []


async def speakers(db: Database) -> list[str]:
    """The chosen ones. An agent that has ended (revoked, or past its end) is not among them any more, whatever the stored list
    still says."""
    ids = _ids(await db.fetchone(_STATE, (SPEAKERS_KEY,)))
    rows = await db.fetchall(
        "SELECT a.id FROM agents a WHERE (a.revoked_at IS NOT NULL OR a.expires_at <= ?)"
        " AND a.id IN (SELECT value FROM json_each(?))",
        (utc_now(), json.dumps(ids)),
    )
    ended = {r["id"] for r in rows}
    return [i for i in ids if i not in ended]


async def drop_speaker(c: aiosqlite.Connection, agent_id: str, by: str) -> None:
    """CHAT-NAMES: a name that comes back is a new choice: it does not come back as a speaker. `c` is an open write transaction."""
    ids = _ids(await _one(c, _STATE, (SPEAKERS_KEY,)))
    if agent_id not in ids:
        return
    ids = [i for i in ids if i != agent_id]
    await _put(c, SPEAKERS_KEY, json.dumps(ids), utc_now(), by)
    await audit(c, by, "trust.speakers", None, {"ids": ids})


async def set_speakers(db: Database, ctx: AuthContext, ids: list[str]) -> list[str]:
    """The whole list, by the owner or an admin."""
    if not is_owner(ctx) and "admin" not in ctx.scopes:
        await refuse(db, ctx, "trust.speakers")
    ids = sorted(set(ids))
    async with db.write() as c:
        for i in ids:
            a = await _one(
                c,
                "SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL AND trust_tier != 'external'"
                " AND kind NOT IN ('human','system')"
                # CHAT-NAMES: nor a chat name given "for now" (a persona with an end)
                " AND (expires_at IS NULL OR id NOT IN (SELECT agent_id FROM personas))",
                (i,),
            )
            if a is None:
                raise HubError(
                    422,
                    "a speaker must be a live agent that is not external, and not a chat name given for now",
                )
        await _put(c, SPEAKERS_KEY, json.dumps(ids), utc_now(), ctx.agent_id)
        await audit(c, ctx.agent_id, "trust.speakers", None, {"ids": ids})
    return ids


async def speaks_for_owner(c: aiosqlite.Connection, agent_id: str, message_id: str) -> bool:
    """May what `agent_id` says in this message of its own count as Ayman's word? `c` is an open write transaction."""
    m = await _one(c, "SELECT sender_id FROM messages WHERE id=?", (message_id,))
    if m is None or m["sender_id"] != agent_id:
        return False
    if agent_id not in _ids(await _one(c, _STATE, (SPEAKERS_KEY,))):
        return False
    now_mode = _as_mode(await _one(c, _STATE, (MODE_KEY,)))
    if now_mode == "off" or not await _judge(c, message_id):
        return True
    if now_mode == "shadow":
        log.info("trust: would refuse %s as his word", message_id)
        return True
    return False


# ---------------------------------------------------------------- taps
def needs_tap(act: str) -> bool:
    return act in ACTS


async def open_tap(
    c: aiosqlite.Connection, act: str, subject: str, asked_by: str, now: datetime
) -> str:
    """Ask him. `asked_by` is the agent as the token says. The same question is not asked twice while it is
    open, and his answer to it, also a no, stands until it is used or expires."""
    if not needs_tap(act):
        raise ValueError("this act needs no tap")
    if not 0 < len(subject) <= MAX_SUBJECT:
        raise ValueError(f"a tap needs a subject of 1-{MAX_SUBJECT} characters")
    at = iso(now)
    same = await _one(
        c,
        "SELECT id FROM owner_taps WHERE act=? AND subject=? AND asked_by=? AND used_at IS NULL AND expires_at > ?",
        (act, subject, asked_by, at),
    )
    if same:
        return same["id"]
    tap_id = new_id()
    await c.execute(
        "INSERT INTO owner_taps(id, act, subject, asked_by, asked_at, expires_at) VALUES (?,?,?,?,?,?)",
        (tap_id, act, subject, asked_by, at, iso(now + timedelta(hours=TAP_HOURS))),
    )
    await audit(c, asked_by, "trust.tap_open", tap_id, {"act": act})
    return tap_id


async def open_taps(db: Database, now: datetime) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT id, act, subject, asked_by, asked_at, expires_at FROM owner_taps"
        " WHERE answered_at IS NULL AND expires_at > ? ORDER BY asked_at",
        (iso(now),),
    )
    return [dict(r) for r in rows]


async def answer_tap(
    db: Database, ctx: AuthContext, tap_id: str, yes: bool, now: datetime
) -> dict[str, Any]:
    if not is_owner(ctx):
        await refuse(db, ctx, "trust.tap_answer", tap_id)
    answer = "yes" if yes else "no"
    async with db.write() as c:
        tap = await _one(c, "SELECT * FROM owner_taps WHERE id=?", (tap_id,))
        if tap is None:
            raise HubError(404, "no such tap")
        if tap["answered_at"]:
            raise HubError(409, "already answered")
        if tap["expires_at"] <= iso(now):
            raise HubError(409, "expired: it has to be asked again")
        await c.execute(
            "UPDATE owner_taps SET answered_at=?, answer=? WHERE id=?", (iso(now), answer, tap_id)
        )
        await audit(
            c, ctx.agent_id, "trust.tap_answer", tap_id, {"act": tap["act"], "answer": answer}
        )
    return {"id": tap_id, "answer": answer}


async def use_tap(
    c: aiosqlite.Connection, tap_id: str, act: str, subject: str, asked_by: str, now: datetime
) -> bool:
    """True once, for exactly the act, subject and asker he said yes to, before it expires. Call it in the transaction that
    does the act."""
    cur = await c.execute(
        "UPDATE owner_taps SET used_at=? WHERE id=? AND act=? AND subject=? AND asked_by=? AND answer='yes'"
        " AND used_at IS NULL AND expires_at > ?",
        (iso(now), tap_id, act, subject, asked_by, iso(now)),
    )
    ok = cur.rowcount == 1
    await audit(c, asked_by, "trust.tap_use", tap_id, {"act": act}, ok=ok)
    return ok


async def purge_taps(c: aiosqlite.Connection, now: datetime) -> int:
    """Answered or expired more than TAP_KEEP_DAYS ago. The audit log keeps that it was asked and answered."""
    cur = await c.execute(
        "DELETE FROM owner_taps WHERE COALESCE(answered_at, expires_at) < ?",
        (iso(now - timedelta(days=TAP_KEEP_DAYS)),),
    )
    return cur.rowcount

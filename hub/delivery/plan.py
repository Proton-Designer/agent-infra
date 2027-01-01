"""PLAN-METER: what the plan (not one agent) has left. Fed by the official `rate_limits` numbers of the Claude Code status line
that the plugin and team hosts already post (hub/delivery/quota.py, only with HUB_QUOTA_AWARE=1).

With no reading newer than STALE_S, or only windows that have reset, it is UNKNOWN, never "plenty". Use only rises
inside a window, and an idle session keeps posting old figures (a status line redrawn from its LAST response, with a fresh
captured_at): of the readings of the latest open window, the highest speaks, whichever session sent it and whenever, EXCEPT after a
reset inside the window (PLAN-RESET: the owner resets his usage mid-week; the window's reset time does not change, so "the highest"
would keep the pre-reset figure for ever, and a long-dead session's old reading with it). Two signs of a reset, both from agent_usage:
  1. LATER REQUEST. A session's `five_hour_resets_at` is the 5-hour window of its last API response; it only moves forward. The week
     figure of a LATER request is never below an earlier one unless usage was reset. So for the week, only the readings of the newest
     5-hour window speak (older ones are older requests: a stale 94 from a session that went quiet, or a stale low one, is not heard).
  2. AGREEMENT, inside one 5-hour window (requests cannot be ordered there): when at least RESET_AGREE distinct sessions report a lower
     figure, captured after the highest reading, the highest reading predates a reset and is dropped (an idle session re-posting an old
     lower figure is one session: it does not lower the meter; a lone active session is believed only through sign 1).
Weekly pace = used % of the week over elapsed % of the week. States:
  EXHAUSTED  week >= 95 % or 5-hour >= 95 %
  CONSERVE   5-hour >= 80 %, or the week is at or ahead of even pace (only once PACE_MIN_USED % is used: on the first day a few
             percent is many times "pace" and says nothing)
  NORMAL     otherwise
  UNKNOWN    no fresh 5-hour figure (and the week alone says neither of the first two)

Claude sends either window alone (it drops one once its reset time has passed). A missing one is never 0 and never "plenty": it is
None and named in `not_reported`. A reading without the 5-hour window cannot be ordered by sign 1; it speaks for the week once no
session has an open 5-hour window."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.messages import system_posts
from hub.rooms.errors import HubError

STALE_S = 300
KEEP_DAYS = 30
BUCKET_S = 300
WEEK_S = 7 * 86400
PACE_MIN_USED = 10.0
FIVE_CONSERVE, FIVE_EXHAUSTED, WEEK_EXHAUSTED = 80.0, 95.0, 95.0
CALM_S = 1800  # an easing is only said once the louder state is this old: no line per wobble around a threshold
DEFAULT_ACCOUNT = "main"
SAME_WINDOW_S = 120  # sessions of one account name the same reset a little differently
RESET_AGREE = 2  # distinct sessions that must report the lower figure (inside one 5-hour window) for it to be a reset
_ALIASES: dict[
    str, str
] = {}  # another name a machine gives an account (its Claude folder) -> the account's label
UNKNOWN, NORMAL, CONSERVE, EXHAUSTED = "UNKNOWN", "NORMAL", "CONSERVE", "EXHAUSTED"
RANK = {NORMAL: 0, CONSERVE: 1, EXHAUSTED: 2}

router = APIRouter(tags=["presence"])


def configure_aliases(pairs: list[str]) -> None:
    """HUB_PLAN_ACCOUNT_ALIASES, "other name=label". A stated fact only: accounts are never matched by their figures."""
    _ALIASES.clear()
    for other, _, label in (x.partition("=") for x in pairs):
        if other.strip() and label.strip():
            _ALIASES[other.strip()] = label.strip()


def canonical(account: str) -> str:
    return _ALIASES.get(account, account)


async def _readings(c: Any, account: str) -> list[Any]:
    """Every session's reading of the account, under any of its names (old rows keep the name they came with)."""
    names = [account, *(other for other, label in _ALIASES.items() if label == account)]
    sql = (
        "SELECT agent_id, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at, captured_at FROM agent_usage"
        f" WHERE account IN ({','.join('?' * len(names))})"
    )
    return list(await (await c.execute(sql, names)).fetchall())


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def window(
    rows: list[Any], pct: str, resets: str, now: datetime
) -> tuple[float | None, str | None]:
    """(the figure that speaks, reset time) of the latest window still open among `rows`. A figure without a reset time counts only
    while fresh. See the module docstring for what speaks inside the window (PLAN-RESET)."""
    ts, fresh = _iso(now), _iso(now - timedelta(seconds=STALE_S))
    have = [r for r in rows if r[pct] is not None]
    open_ = [r for r in have if r[resets] is not None and r[resets] > ts]
    latest = max((r[resets] for r in open_), default=None)
    if latest is not None:
        floor = _iso(_t(latest) - timedelta(seconds=SAME_WINDOW_S))
        open_ = [r for r in open_ if r[resets] >= floor]
    if (
        pct == "seven_day_pct"
    ):  # sign 1: only the newest 5-hour window (the latest requests) speaks for the week
        dated = [r for r in open_ if r["five_hour_resets_at"]]
        newest = max((r["five_hour_resets_at"] for r in dated), default=None)
        if (
            newest is not None
        ):  # sessions of one window stamp its end a little differently: group like the week does
            floor = _iso(_t(newest) - timedelta(seconds=SAME_WINDOW_S))
            open_ = [
                r
                for r in open_
                if (r["five_hour_resets_at"] or "") >= floor
                or (r["five_hour_resets_at"] is None and newest <= ts and r["captured_at"] > newest)
            ]
    open_ = _after_reset(open_, pct)
    undated = [r for r in have if r[resets] is None and r["captured_at"] >= fresh]
    return max((r[pct] for r in open_ + undated), default=None), latest


def _after_reset(rows: list[Any], pct: str) -> list[Any]:
    """Sign 2: drop the readings that predate a reset that RESET_AGREE distinct sessions agree on (lower, captured after the highest)."""
    if len(rows) < 1 + RESET_AGREE:
        return rows
    top = max(rows, key=lambda r: (r[pct], r["captured_at"]))
    lower = [r for r in rows if r[pct] < top[pct] and r["captured_at"] > top["captured_at"]]
    if len({r["agent_id"] for r in lower}) < RESET_AGREE:
        return rows
    since = min(r["captured_at"] for r in lower)
    return [r for r in rows if r["captured_at"] >= since and r[pct] <= max(x[pct] for x in lower)]


async def record_series(c: Any, row: dict[str, Any], account: str, now: datetime) -> None:
    """Inside the transaction that stores the reading (`row` as hub.delivery.quota.record builds it). A point holds the
    account's figures (see `window`), not the one session's."""
    if now - _t(row["c"]) > timedelta(seconds=STALE_S):
        return  # an old file read again: not a point of the series
    rows = await _readings(c, account)
    five, _ = window(rows, "five_hour_pct", "five_hour_resets_at", now)
    week, week_resets = window(rows, "seven_day_pct", "seven_day_resets_at", now)
    bucket = _iso(datetime.fromtimestamp(_t(row["c"]).timestamp() // BUCKET_S * BUCKET_S, UTC))
    await c.execute(
        "INSERT INTO plan_readings(account, bucket, at, five_hour_pct, seven_day_pct, seven_day_resets_at)"
        " VALUES (?,?,?,?,?,?) ON CONFLICT(account, bucket) DO UPDATE SET at=excluded.at,"
        " five_hour_pct=excluded.five_hour_pct, seven_day_pct=excluded.seven_day_pct,"
        " seven_day_resets_at=excluded.seven_day_resets_at WHERE excluded.at >= plan_readings.at",
        (account, bucket, row["c"], five, week if week_resets else None, week_resets),
    )
    await c.execute(
        "DELETE FROM plan_readings WHERE at < ?", (_iso(now - timedelta(days=KEEP_DAYS)),)
    )


def judge(
    five: float | None, week: float | None, week_resets_at: str | None, now: datetime
) -> dict[str, Any]:
    """State and pace from figures already known to be fresh and inside their windows."""
    elapsed = ratio = ahead = None
    if week is not None and week_resets_at:
        left = (_t(week_resets_at) - now).total_seconds()
        elapsed = min(100.0, max(0.0, (WEEK_S - left) / WEEK_S * 100))
        if elapsed > 0:
            ratio = week / elapsed
            ahead = week - elapsed
    if (five or 0) >= FIVE_EXHAUSTED or (week or 0) >= WEEK_EXHAUSTED:
        state = EXHAUSTED
    elif (five or 0) >= FIVE_CONSERVE or (
        ratio is not None and ratio >= 1.0 and (week or 0) >= PACE_MIN_USED
    ):
        state = CONSERVE
    elif five is None:
        state = UNKNOWN
    else:
        state = NORMAL
    return {
        "state": state,
        "elapsed_pct": None if elapsed is None else round(elapsed, 1),
        "pace_ratio": None if ratio is None else round(ratio, 2),
        "ahead_points": None if ahead is None else round(ahead),
    }


async def usage(
    db: Database, account: str = DEFAULT_ACCOUNT, now: datetime | None = None
) -> dict[str, Any]:
    """The account's figures, judged. Figures that cannot be trusted are None."""
    now = now or datetime.now(UTC)
    account = canonical(account)
    async with db.read() as c:
        rows = await _readings(c, account)
    newest = max((r["captured_at"] for r in rows), default=None)
    age = None if newest is None else max(0, int((now - _t(newest)).total_seconds()))
    five = week = None
    five_resets = week_resets = None
    if age is not None and age <= STALE_S:
        five, five_resets = window(rows, "five_hour_pct", "five_hour_resets_at", now)
        week, week_resets = window(rows, "seven_day_pct", "seven_day_resets_at", now)
        if week_resets is None:
            week = None  # a week without its reset time has no pace
    said = judge(five, week, week_resets if week is not None else None, now)
    return {
        "account": account,
        "state": said["state"],
        "not_reported": []  # windows a fresh reading does not have
        if five is None and week is None
        else [name for name, v in (("five_hour", five), ("seven_day", week)) if v is None],
        "five_hour": None if five is None else {"used_pct": five, "resets_at": five_resets},
        "seven_day": None
        if week is None
        else {
            "used_pct": week,
            "resets_at": week_resets,
            "elapsed_pct": said["elapsed_pct"],
            "pace_ratio": said["pace_ratio"],
            "ahead_points": said["ahead_points"],
        },
        "captured_at": newest,
        "age_s": age,
    }


async def accounts(db: Database) -> list[str]:
    rows = await db.fetchall("SELECT DISTINCT account FROM agent_usage ORDER BY account")
    return sorted({canonical(r["account"]) for r in rows})


async def account_of(db: Database, agent_id: str) -> str | None:
    r = await db.fetchone("SELECT account FROM agent_usage WHERE agent_id=?", (agent_id,))
    return None if r is None else canonical(r["account"])


async def saving(db: Database, agent_id: str, now: datetime | None = None) -> bool:
    """Is the agent's plan in CONSERVE or worse? False for an agent that never reported usage, and when UNKNOWN."""
    account = await account_of(db, agent_id)
    if account is None:
        return False
    return (await usage(db, account, now))["state"] in (CONSERVE, EXHAUSTED)


async def watch(db: Database, notifier: Any, now: datetime | None = None) -> list[tuple[str, str]]:
    """Say a change of state once, as one fixed line in #ops. UNKNOWN says nothing and forgets nothing."""
    now = now or datetime.now(UTC)
    said: list[tuple[str, str]] = []
    for account in await accounts(db):
        state = (await usage(db, account, now))["state"]
        if state == UNKNOWN:
            continue

        async def news(account: str = account, state: str = state) -> tuple[bool, Any]:
            was = await db.fetchone(
                "SELECT state, changed_at FROM plan_state WHERE account=?", (account,)
            )
            if was is None:
                return True, None
            calm = now - _t(was["changed_at"]) >= timedelta(seconds=CALM_S)
            return was["state"] != state and (RANK[state] >= RANK[was["state"]] or calm), was

        if not (await news())[0]:  # the usual case: no write turn
            continue
        seq = None
        async with db.write() as c:
            is_new, was = await news()  # as it is now: said once, by whoever writes it down
            if not is_new:
                continue
            await c.execute(
                "INSERT INTO plan_state(account, state, changed_at) VALUES (?,?,?)"
                " ON CONFLICT(account) DO UPDATE SET state=excluded.state, changed_at=excluded.changed_at",
                (account, state, _iso(now)),
            )
            if was is not None or state != NORMAL:  # the first NORMAL is not news
                seq = await system_posts.insert_shared(c, f"plan_{state.lower()}")
                said.append((account, state))
        if seq is not None and notifier is not None:
            await system_posts.published(notifier, system_posts.OPS_ROOM, seq)
    return said


@router.get("/v1/plan/usage")
async def plan_usage(
    request: Request,
    account: str = DEFAULT_ACCOUNT,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if ctx.tier not in ("owner", "local"):
        raise HubError(403, "plan usage is for the owner's own agents")
    if not request.app.state.settings.quota_aware:
        return {"enabled": False}
    return {"enabled": True, **await usage(db, account[:40])}

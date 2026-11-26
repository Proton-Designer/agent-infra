"""Context-window use of every agent (TASK-194): what an agent reports about itself, merged with what the team supervisor reports.

Sources: `self` (hub_channel reads its OWN session transcript: tokens over the model's real window, see hub_teams.policies.window_for) and
`supervisor` (team_member_state: the status line's `ctx NN%`, else the transcript). A fresh self-report (< FRESH_SELF_S) wins; otherwise the
newer of the two. Unknown stays unknown (None): it is never shown as 0. Numbers only, never text."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from hub.db.conn import Database
from hub.db.util import now as now_iso

FRESH_SELF_S = 60  # a self-report younger than this beats the supervisor's number
STALE_S = 120  # older than this: the card shows its age
CLAMP_GAP = 15  # a fresh supervisor number this many points ABOVE a fresh self-report wins: an agent must not be able to look cooler than its transcript says
WARN_PCT, BAD_PCT = 50, 70  # green < 50, amber 50-70, red > 70 (the compaction rule is 70)


def _t(s: str | None) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def level(pct: float | None) -> str:
    if pct is None:
        return "unknown"
    return "bad" if pct > BAD_PCT else "warn" if pct >= WARN_PCT else "ok"


async def record(
    db: Database,
    agent_id: str,
    *,
    pct: float | None,
    tokens: int | None = None,
    window: int | None = None,
    model: str = "",
    reason: str = "",
) -> None:
    """Store the agent's own report (identity from the token, decided by the caller). Idempotent: one row per agent."""
    async with db.write() as c:
        await c.execute(
            "INSERT INTO agent_context(agent_id, ctx_pct, tokens, window, model, reason, reported_at) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(agent_id) DO UPDATE SET ctx_pct=excluded.ctx_pct, tokens=excluded.tokens, window=excluded.window,"
            " model=excluded.model, reason=excluded.reason, reported_at=excluded.reported_at",
            (agent_id, pct, tokens, window, model[:80] or None, reason[:80] or None, now_iso()),
        )


async def self_reports(db: Database, ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT agent_id, ctx_pct, tokens, window, model, reason, reported_at FROM agent_context"
        + (f" WHERE agent_id IN ({','.join('?' * len(ids))})" if ids else ""),
        tuple(ids or ()),
    )
    return {r["agent_id"]: dict(r) for r in rows}


def self_wins(own_pct: float, sup_pct: float | None) -> bool:
    """Should a fresh self-report beat a fresh supervisor number? Yes, unless the supervisor reads more than CLAMP_GAP points higher."""
    return sup_pct is None or sup_pct - own_pct <= CLAMP_GAP


def fresh_self(own: dict[str, Any], now: datetime | None = None) -> bool:
    """True when this self-report is younger than FRESH_SELF_S."""
    return ((now or datetime.now(UTC)).timestamp() - _t(own.get("reported_at"))) < FRESH_SELF_S


def choose(
    sup_pct: float | None,
    sup_at: str | None,
    own: dict[str, Any] | None,
    now: datetime | None = None,
    *,
    reports: bool = True,
) -> dict[str, Any]:
    """The context view of one agent. `reports` = False for an app that cannot report (a cloud assistant): "not reported by this app"."""
    ts = (now or datetime.now(UTC)).timestamp()
    own_pct = own["ctx_pct"] if own else None
    own_at = own["reported_at"] if own else None
    cands: list[tuple[float, float, str, str | None]] = []
    if sup_pct is not None and sup_at:
        cands.append((_t(sup_at), float(sup_pct), "supervisor", sup_at))
    if own_pct is not None and own_at:
        cands.append((_t(own_at), float(own_pct), "self", own_at))
    pick = None
    sup_fresh = sup_pct is not None and bool(sup_at) and ts - _t(sup_at) < STALE_S
    if (
        own_pct is not None
        and own_at
        and ts - _t(own_at) < FRESH_SELF_S
        and self_wins(float(own_pct), float(sup_pct) if sup_fresh and sup_pct is not None else None)
    ):
        pick = (_t(own_at), float(own_pct), "self", own_at)
    elif own_pct is not None and own_at and ts - _t(own_at) < FRESH_SELF_S and sup_fresh and sup_at:
        pick = (
            _t(sup_at),
            float(sup_pct or 0),
            "supervisor",
            sup_at,
        )  # the clamp: the supervisor reads much higher than the agent says
    elif cands:
        pick = max(cands, key=lambda c: c[0])
    if pick is None:
        if not reports and not own:
            why = "not reported by this app"
        else:
            why = (own or {}).get("reason") or "not reported yet"
        return {"pct": None, "level": "unknown", "label": "unknown", "source": None, "at": None, "age_s": None,
                "stale": False, "tip": f"Context: unknown ({why})"}  # fmt: skip
    at_s, pct, src, at_iso = pick
    age = max(0, int(ts - at_s))
    pct = round(max(0.0, min(100.0, pct)), 1)
    stale = age > STALE_S
    when = f" · {age // 60} min ago" if stale else ""
    return {"pct": pct, "level": level(pct), "label": f"{round(pct)}%", "source": src, "at": at_iso, "age_s": age,
            "stale": stale, "tip": f"Context {round(pct)}% (from {'the agent itself' if src == 'self' else 'the team supervisor'}{when})"}  # fmt: skip

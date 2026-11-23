"""Security page read models (docs/70-control-center.md section 3): tokens, the audit viewer, the exposure check and
the ring/bridge kill switches. Explicit column allow-lists; no token hash, no secret, no audit `detail` beyond a few
whitelisted scalar keys; untrusted text goes through `clean()` and is autoescaped by Jinja."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from typing import Any

from hub.console.service import ago
from hub.console.text import clean
from hub.db.conn import Database

AUDIT_PAGE = 50
ACTOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,63}$")
ACTION_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")
ID_RE = re.compile(r"^[0-9A-Za-z]{10,40}$")
DETAIL_KEYS = (
    "ok",
    "reason",
    "kind",
    "scope",
    "action",
    "room",
    "state",
)  # scalar detail keys shown, nothing else
TOGGLES = {  # name -> (slack_state key, label, what it stops)
    "ring": ("ring_off", "Spectre ring", "the one fixed sentence that wakes Instinct (pending rings are kept)"),
    "bridge": ("bridge_off", "Slack bridge", "both directions: hub -> Slack posts and Slack -> hub messages are held, not dropped"),
}  # fmt: skip


def _rotate_days() -> int:
    try:
        return max(1, int(os.environ.get("HUB_TOKEN_ROTATE_DAYS", "90")))
    except ValueError:
        return 90


async def tokens_view(db: Database, when: datetime | None = None) -> list[dict[str, Any]]:
    """One row per agent with a live token: ages and counts only (the hash column is never selected). Rotate and
    revoke live on the Agents page; a token older than HUB_TOKEN_ROTATE_DAYS or expiring within 14 days is flagged."""
    when = when or datetime.now(UTC)
    iso = when.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    rows = await db.fetchall(
        "SELECT a.id, a.kind, a.trust_tier AS tier, a.lifecycle, MIN(t.created_at) AS first,"
        " MAX(t.last_used_at) AS used, MIN(t.expires_at) AS expires, COUNT(*) AS n"
        " FROM tokens t JOIN agents a ON a.id = t.agent_id"
        " WHERE t.revoked_at IS NULL AND a.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > ?)"
        " AND a.lifecycle = 'permanent' GROUP BY a.id ORDER BY MIN(t.created_at)",
        (iso,),
    )
    limit = _rotate_days()
    out = []
    for r in rows:
        age_d = _days_between(r["first"], when)
        exp_d = _days_between(iso, _parse(r["expires"])) if r["expires"] else None
        flag = (
            "rotate"
            if age_d is not None and age_d >= limit
            else ("expiring" if exp_d is not None and exp_d < 14 else "")
        )
        out.append({
            "id": clean(r["id"], 64), "kind": clean(r["kind"], 20), "tier": clean(r["tier"], 10),
            "age": ago(r["first"], when), "used": ago(r["used"], when) if r["used"] else "never",
            "expires": "never" if not r["expires"] else (f"in {exp_d} d" if exp_d is not None else "?"),
            "tokens": r["n"], "flag": flag,
        })  # fmt: skip
    return out


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def _days_between(a: Any, b: Any) -> int | None:
    ta = a if isinstance(a, datetime) else _parse(a)
    tb = b if isinstance(b, datetime) else _parse(b)
    if ta is None or tb is None:
        return None
    return int((tb - ta).total_seconds() // 86400)


def audit_filters(actor: str, action: str, ok: str, before: str) -> dict[str, str]:
    """Validated filters; anything malformed is dropped (never put into SQL text, always bound)."""
    return {
        "actor": actor if ACTOR_RE.match(actor or "") else "",
        "action": action if ACTION_RE.match(action or "") else "",
        "ok": ok if ok in ("yes", "no") else "",
        "before": before if ID_RE.match(before or "") else "",
    }


def _like(s: str) -> str:
    return "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def audit_view(
    db: Database, f: dict[str, str], when: datetime | None = None
) -> dict[str, Any]:
    when = when or datetime.now(UTC)
    where, args = ["1=1"], []
    if f["actor"]:
        where.append("agent_id = ?")
        args.append(f["actor"])
    if f["action"]:
        where.append("action LIKE ? ESCAPE '\\'")
        args.append(_like(f["action"]))
    if f["ok"]:
        # json_valid guard: one non-JSON detail row must not turn the whole viewer into a 500
        where.append(
            "CASE WHEN json_valid(detail) THEN json_extract(detail, '$.ok') END IS "
            + ("1" if f["ok"] == "yes" else "0")
        )
    if f["before"]:
        where.append("id < ?")
        args.append(f["before"])
    rows = await db.fetchall(
        "SELECT id, at, agent_id, action, target, detail FROM audit_log WHERE "
        + " AND ".join(where)  # fixed fragments only
        + " ORDER BY id DESC LIMIT ?",
        (*args, AUDIT_PAGE + 1),
    )
    out = []
    for r in rows[:AUDIT_PAGE]:
        try:
            d = json.loads(r["detail"]) if r["detail"] else {}
        except ValueError:
            d = {}
        extra = {
            k: clean(d[k], 40) for k in DETAIL_KEYS if k != "ok" and isinstance(d.get(k), (str, int, float)) and not isinstance(d.get(k), bool)
        } if isinstance(d, dict) else {}  # fmt: skip
        out.append({
            "id": r["id"], "ago": ago(r["at"], when), "at": r["at"], "actor": clean(r["agent_id"] or "—", 64),
            "action": clean(r["action"], 40), "target": clean(r["target"], 40),
            "ok": (d.get("ok") if isinstance(d, dict) else None), "extra": extra,
        })  # fmt: skip
    return {
        "rows": out,
        "filters": f,
        "older": out[-1]["id"] if len(rows) > AUDIT_PAGE and out else None,
    }


def exposure_view(app_state: Any) -> dict[str, Any]:
    w = getattr(app_state, "exposure_watch", None)
    if w is None:
        return {"enabled": False, "ok": None, "ago": "never"}
    return {"enabled": True, "ok": w.last_ok, "ago": ago(w.last_at) if w.last_at else "not run yet"}


async def toggles_view(db: Database, app_state: Any) -> list[dict[str, Any]]:
    bridge = getattr(app_state, "slack_bridge", None)
    out = []
    for name, (key, label, stops) in TOGGLES.items():
        configured = bridge is not None and (
            name == "bridge" or getattr(bridge, "ringer", None) is not None
        )
        row = await db.fetchone("SELECT value FROM slack_state WHERE key=?", (key,))
        out.append({
            "name": name, "label": label, "stops": stops, "configured": configured,
            "off": bool(row and row["value"] == "1"),
        })  # fmt: skip
    return out


async def set_toggle(
    db: Database,
    name: str,
    off: bool,
    audit_row: tuple[str, dict[str, Any]] | None = None,
) -> None:
    """Flip a kill switch. `audit_row` = (actor, detail): the audit row is written in the SAME transaction, so the switch
    can never change without its audit record (and an audit failure leaves the switch where it was)."""
    key = TOGGLES[name][0]
    async with db.write() as c:
        await c.execute(
            "INSERT INTO slack_state(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, "1" if off else "0"),
        )
        if audit_row is not None:
            from hub.auth.audit import audit

            await audit(c, audit_row[0], "console.toggle", name, audit_row[1])

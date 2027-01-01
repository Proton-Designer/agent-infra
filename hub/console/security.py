"""Security page read models (docs/70-control-center.md section 3): tokens, the audit viewer, the exposure check and
the ring/bridge kill switches. Explicit column allow-lists; no token hash, no secret, no audit `detail` beyond a few
whitelisted scalar keys; untrusted text goes through `clean()` and is autoescaped by Jinja."""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from typing import Any

from hub.agents.label import owner_label
from hub.console.service import ago
from hub.console.text import clean
from hub.db.conn import Database
from hub.oauth import families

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
    "more",  # a counted row: so many more of the same (hub/auth/denials.py)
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
    revoke live on the Agents page; a token older than HUB_TOKEN_ROTATE_DAYS or expiring within 14 days is flagged.
    "Expires" is when the agent can no longer connect: its last token, or never while a sign-in renews it."""
    when = when or datetime.now(UTC)
    iso = when.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    rows = await db.fetchall(
        "SELECT a.id, a.display_name AS name, a.kind, a.trust_tier AS tier, a.lifecycle, MIN(t.created_at) AS first,"
        " MAX(t.last_used_at) AS used, COUNT(*) AS n,"
        " CASE WHEN COUNT(*) = COUNT(t.expires_at) THEN MAX(t.expires_at) END AS expires"
        " FROM tokens t JOIN agents a ON a.id = t.agent_id"
        " WHERE t.revoked_at IS NULL AND a.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > ?)"
        " AND a.lifecycle = 'permanent' GROUP BY a.id ORDER BY MIN(t.created_at)",
        (iso,),
    )
    limit = _rotate_days()
    renews = {
        r["agent_id"]
        for r in await db.fetchall(
            f"SELECT DISTINCT agent_id FROM oauth_refresh WHERE {families.LIVE}", (iso,)
        )  # noqa: S608
    }
    out = []
    for r in rows:
        age_d = _days_between(r["first"], when)
        expires = None if r["id"] in renews else r["expires"]
        exp_d = _days_between(iso, _parse(expires)) if expires else None
        flag = (
            "rotate"
            if age_d is not None and age_d >= limit
            else ("expiring" if exp_d is not None and exp_d < 14 else "")
        )
        out.append({
            "id": clean(r["id"], 64), "name": owner_label(r["id"], clean(r["name"] or r["id"], 40)), "kind": clean(r["kind"], 20), "tier": clean(r["tier"], 10),
            "age": ago(r["first"], when), "used": ago(r["used"], when) if r["used"] else "never",
            "expires": "renews itself" if r["id"] in renews else ("never" if not expires else (f"in {exp_d} d" if exp_d is not None else "?")),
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


BACKUP_WARN_H = 26.0  # the nightly backup should never be older than a day plus slack


def _tile(
    key: str, label: str, value: str, state: str, sub: str = "", href: str = ""
) -> dict[str, str]:
    return {"key": key, "label": label, "value": value, "state": state, "sub": sub, "href": href}


def tiles(
    *,
    paused: bool,
    exposure: dict[str, Any],
    dod: dict[str, Any],
    backup_age_s: float | None,
    pending: int | None,
) -> list[dict[str, str]]:
    """The five status tiles at the top of the page. `state` is ok | warn | bad | off, which the template maps to a colour AND a
    word, so the meaning never rests on colour alone."""
    out = [
        _tile("pause", "Global pause", "Paused" if paused else "Running", "bad" if paused else "ok",
              "Every send except yours is held." if paused else "Sends flow normally."),
    ]  # fmt: skip
    if not exposure["enabled"]:
        out.append(
            _tile(
                "exposure",
                "Public exposure",
                "Watch off",
                "off",
                "The exposure check is not running.",
                "#switches",
            )
        )
    elif exposure["ok"] is None:
        out.append(
            _tile(
                "exposure",
                "Public exposure",
                "Not checked",
                "warn",
                "No check has run yet.",
                "#switches",
            )
        )
    elif exposure["ok"]:
        out.append(
            _tile(
                "exposure",
                "Public exposure",
                "Nothing public",
                "ok",
                f"Checked {exposure['ago']} ago.",
                "#switches",
            )
        )
    else:
        out.append(
            _tile(
                "exposure",
                "Public exposure",
                "Failing",
                "bad",
                "Something may be exposed.",
                "#switches",
            )
        )
    if dod.get("error"):
        out.append(
            _tile(
                "health",
                "Self-check",
                "Unreadable",
                "warn",
                "The checks could not be read.",
                "#health",
            )
        )
    else:
        bad = int(dod.get("bad") or 0)
        out.append(_tile("health", "Self-check", f"{bad} failing" if bad else "All passing", "bad" if bad else "ok",
                         "Open the failing checks." if bad else "Drills, red-team and self-test.", "#health"))  # fmt: skip
    if backup_age_s is None:
        out.append(_tile("backup", "Last backup", "None yet", "warn", "No backup file was found."))
    else:
        h = backup_age_s / 3600
        age = (
            f"{round(backup_age_s / 60)} min"
            if h < 1.5
            else (f"{round(h)} h" if h < 48 else f"{round(h / 24)} d")
        )
        out.append(_tile("backup", "Last backup", f"{age} ago", "warn" if h > BACKUP_WARN_H else "ok",
                         "Older than a day." if h > BACKUP_WARN_H else "Within the last day."))  # fmt: skip
    if pending is None:
        out.append(
            _tile(
                "requests",
                "Connection requests",
                "Off",
                "off",
                "Cloud connections are switched off.",
                "#connections",
            )
        )
    else:
        out.append(_tile("requests", "Connection requests", str(pending) if pending else "None", "warn" if pending else "ok",
                         "Waiting for your approval." if pending else "Nothing is waiting.", "#connections"))  # fmt: skip
    return out


# the same session registered under another agent id leaves the older agent's wake pointing at it: hub_node refuses every such
# ring (`agent_mismatch`), silently. The newest registration is the session's agent; the others are said here.
# "Newest" is the order the audit rows were WRITTEN (rowid: the log is append-only, one writer), not their `at`: that has
# millisecond steps, and two registrations in one millisecond tied, which named the OLDER agent as the newer one.
_SESSION_WAKES = (
    "SELECT a.id AS id, json_extract(a.wake,'$.target.session_id') AS sid,"
    " (SELECT MAX(l.rowid) FROM audit_log l WHERE l.action='agent.wake' AND l.target=a.id) AS written"
    " FROM agents a WHERE json_valid(a.wake) AND json_extract(a.wake,'$.type') IN ('resume','tmux')"
    " AND json_extract(a.wake,'$.target.session_id') IS NOT NULL"
)


async def stale_wakes(db: Database) -> dict[str, str]:
    """{agent whose wake is stale: the agent the session registered as since}. An agent that is revoked rings nobody and is not
    listed, but it can still be the newer one."""
    rows = await db.fetchall(_SESSION_WAKES)
    revoked = {
        r["id"] for r in await db.fetchall("SELECT id FROM agents WHERE revoked_at IS NOT NULL")
    }
    newest: dict[str, tuple[int, str]] = {}
    for r in rows:
        if r["written"] and r["written"] > newest.get(r["sid"], (0, ""))[0]:
            newest[r["sid"]] = (r["written"], r["id"])
    return {
        r["id"]: newest[r["sid"]][1]
        for r in rows
        if r["sid"] in newest and newest[r["sid"]][1] != r["id"] and r["id"] not in revoked
    }


def access_rows(
    tokens: list[dict[str, Any]],
    services: list[dict[str, Any]],
    stale: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Agents' tokens and background services in ONE list: rows that need attention first, then agents, then services.
    Each row is a name (the id muted underneath only when it differs) and chips for kind, tier, age, last use and expiry."""
    rows: list[dict[str, Any]] = []
    for t in tokens:
        rows.append({
            "id": t["id"], "name": t["name"], "service": False, "kind": t["kind"], "tier": t["tier"], "age": t["age"],
            "used": t["used"], "expires": t["expires"], "flag": t["flag"], "detail": "", "status": "", "token": True,
        })  # fmt: skip
    for c in services:
        tk = c.get("token")
        rows.append({
            "id": c["id"], "name": c["name"], "service": True, "kind": "service", "tier": "", "age": tk["age"] if tk else "",
            "used": c.get("seen") or "never", "expires": tk["expires"] if tk else "", "flag": "" if tk else "no token",
            "detail": c.get("about") or "", "status": c.get("status") or "", "token": bool(tk),
        })  # fmt: skip
    for row in rows:
        if newer := (stale or {}).get(row["id"]):
            # a hint only: an agent writes its own wake, so it can make another row look stale
            row["flag"] = row["flag"] or "stale wake?"
            row["detail"] = (
                f"Advisory (agents report their own wake): its wake points at a session now registered as {clean(newer, 64)}, "
                f"so rings are refused. Check which session is real, then clear it: hub agent wake {clean(row['id'], 64)} --clear"
            )
    rows.sort(key=lambda r: (0 if r["flag"] else 1, 1 if r["service"] else 0))
    return rows

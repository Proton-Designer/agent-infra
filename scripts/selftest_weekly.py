#!/usr/bin/env python3
"""SELFTEST-EXERCISE: the weekly parts of the self-test that nothing else re-runs.

    selftest_weekly.py busy  [--db PATH]                    exit 0 and say why when the team is busy NOW, 3 and `quiet` when quiet, 2 when it cannot tell (the restart drill needs the 3)
    selftest_weekly.py probe [--db PATH] [--hub-url URL] [--wait-s N] [--dry-run]
                                                            DM each LIVE agent a content-free one-word probe and record who answered

`probe` is the weekly DM round trip dod-check looks for (the agent received a DM AND sent something): the probe is the DM, the one-word
answer is the send; the hub's own messages are the record, dod-check reads those. Who is probed: a permanent, non-revoked claude_code agent
that is a member of a RUNNING team, or jarvis-orch, librarian, team-provisioner-*; only when it is live (a heartbeat in the last 90 min) and
has no round trip in the last 5 days already (so a healthy agent is not woken for nothing). Never: connectors, voice, Spectre, revoked or
retired agents, members of paused or stopped teams, service and plumbing identities, supervisors and provisioners (no LLM: their liveness
is their machine/presence reports, never a DM). The probe text is fixed (no hub content, no ids) and says plainly that NO REPLY is needed.
A probe counts as a round trip when the hub sees it DELIVERED AND READ by the agent (its read cursor passed it, a displayed/channel record
names it, or an ack), or when the agent answers it: an agent that rightly does not obey a peer's message is not a failure.
The token is HUB_TOKEN_SELFTEST (environment only, never argv, never printed); the hub URL must be https or loopback http.
Evidence: <drills>/roundtrip-probe-<UTC>.txt, first line `RESULT: PASS|FAIL`, then one `<agent> replied|read|unread|send-failed` line each."""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dod_check  # noqa: E402  (the same service / plumbing classification the check itself uses)

PROBE_TEXT = "Weekly self-test probe (automatic). No reply and no action are needed: the hub only checks that this message reached you and was read."
LIVE_MIN = 90  # a heartbeat this recent = live
HAVE_TRIP_DAYS = 5.0  # a round trip this recent = nothing to probe
ALWAYS = ("jarvis-orch", "librarian")
NO_LLM = ("team-provisioner*",)  # supervisors: alive = their machine reports, not a DM
AYMAN_ACTIVE_MIN = 30  # the reboot drill never runs within this long of Ayman being active
BUSY_STATES = ("busy", "compacting")
BUSY_WINDOW_MIN = 10
WORKING_WINDOW_MIN = 15
DATA = Path(
    os.environ.get("AGENT_INFRA_DATA") or Path.home() / "Library/Application Support/agent-infra"
)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def busy(db: Path, now: datetime) -> str | None:
    """Why the team is busy right now (a fixed phrase), or None when it is quiet: a member reporting busy/compacting, an agent whose
    presence is busy, or a task being worked on, all within the last minutes."""
    con = connect(db)
    try:
        since = iso(now - timedelta(minutes=BUSY_WINDOW_MIN))
        marks = ",".join("?" * len(BUSY_STATES))
        if con.execute(
            f"SELECT 1 FROM team_member_state WHERE state IN ({marks}) AND reported_at >= ? LIMIT 1",  # noqa: S608 (fixed text)
            (*BUSY_STATES, since),
        ).fetchone():
            return "a team member is busy"
        if con.execute(
            "SELECT 1 FROM presence p JOIN agents a ON a.id = p.agent_id WHERE p.status = 'busy' AND p.heartbeat_at >= ?"
            " AND a.kind NOT IN ('human', 'system') LIMIT 1",
            (since,),
        ).fetchone():
            return "an agent is busy"
        if con.execute(
            "SELECT 1 FROM tasks WHERE state = 'working' AND updated_at >= ? LIMIT 1",
            (iso(now - timedelta(minutes=WORKING_WINDOW_MIN)),),
        ).fetchone():
            return "a task is being worked on"
        mins = iso(now - timedelta(minutes=AYMAN_ACTIVE_MIN))
        if (
            con.execute(
                "SELECT 1 FROM messages WHERE sender_id = 'ayman' AND created_at >= ? LIMIT 1",
                (mins,),
            ).fetchone()
            or con.execute(
                "SELECT 1 FROM presence WHERE agent_id = 'ayman' AND heartbeat_at >= ? LIMIT 1",
                (mins,),
            ).fetchone()
        ):
            return "Ayman is active"
        return None
    finally:
        con.close()


def pick(db: Path, now: datetime) -> tuple[list[str], dict[str, str]]:
    """(agents to probe, {agent: why not}) over every candidate."""
    con = connect(db)
    try:
        running = {
            r["agent_id"]
            for r in con.execute(
                "SELECT tm.agent_id FROM team_members tm JOIN teams t ON t.id = tm.team_id"
                " WHERE tm.removed_at IS NULL AND t.status = 'running'"
            )
        }
        every_member = {
            r["agent_id"]
            for r in con.execute("SELECT agent_id FROM team_members WHERE removed_at IS NULL")
        }
        live_since = iso(now - timedelta(minutes=LIVE_MIN))
        trip_since = iso(now - timedelta(days=HAVE_TRIP_DAYS))
        probe: list[str] = []
        skipped: dict[str, str] = {}
        for a in con.execute(
            "SELECT a.id, a.kind, p.heartbeat_at,"
            " (SELECT COUNT(*) FROM messages m WHERE m.sender_id = a.id AND m.created_at > ?) AS sent,"
            " (SELECT COUNT(*) FROM messages m JOIN rooms r ON r.id = m.room_id AND r.kind = 'dm'"
            "   JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = a.id"
            "   WHERE m.sender_id <> a.id AND m.created_at > ?) AS rcvd"
            " FROM agents a LEFT JOIN presence p ON p.agent_id = a.id"
            " WHERE a.revoked_at IS NULL AND a.lifecycle = 'permanent' AND a.kind = 'claude_code' ORDER BY a.id",
            (trip_since, trip_since),
        ):
            aid = a["id"]
            if (
                dod_check.is_plumbing(aid)
                or dod_check.is_service(aid)
                or any(fnmatch.fnmatchcase(aid, p) for p in NO_LLM)
            ):
                continue
            named = any(fnmatch.fnmatchcase(aid, p) for p in ALWAYS)
            if not named and aid not in every_member:
                continue
            if aid in every_member and aid not in running and not named:
                skipped[aid] = "its team is not running"
            elif not a["heartbeat_at"] or a["heartbeat_at"] < live_since:
                skipped[aid] = "not live"
            elif a["sent"] and a["rcvd"]:
                skipped[aid] = "has a round trip already"
            else:
                probe.append(aid)
        return probe, skipped
    finally:
        con.close()


def check_url(url: str) -> str:
    u = urlsplit(url)
    if u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")):
        return url.rstrip("/")
    raise SystemExit("selftest_weekly: the hub URL must be https or loopback http")


def send_dm(hub: str, token: str, agent: str) -> dict | None:
    """The hub's answer ({id, seq, ...}) or None when the send failed."""
    req = urllib.request.Request(
        f"{hub}/v1/dm/{agent}/messages",
        data=json.dumps({"body": PROBE_TEXT}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:  # noqa: S310 (scheme checked above)
            if not 200 <= r.status < 300:
                return None
            got = json.loads(r.read() or b"{}")
            return got if isinstance(got, dict) else {}
    except (urllib.error.URLError, OSError, ValueError):
        return None


def answered(db: Path, agent: str, since: str) -> bool:
    con = connect(db)
    try:
        return (
            con.execute(
                "SELECT 1 FROM messages m JOIN rooms r ON r.id = m.room_id AND r.kind = 'dm'"
                " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = 'selftest'"
                " WHERE m.sender_id = ? AND m.created_at > ? LIMIT 1",
                (agent, since),
            ).fetchone()
            is not None
        )
    finally:
        con.close()


def read_by(db: Path, agent: str, msg_id: str) -> bool:
    """The hub saw the probe DELIVERED AND READ by `agent`: its read cursor in that DM passed it, its session reported it displayed
    (hub_state displayed:<agent>), or it acked it."""
    con = connect(db)
    try:
        m = con.execute("SELECT room_id, seq FROM messages WHERE id = ?", (msg_id,)).fetchone()
        if m is None:
            return False
        if con.execute(
            "SELECT 1 FROM members WHERE room_id = ? AND agent_id = ? AND last_read_seq >= ?",
            (m["room_id"], agent, m["seq"]),
        ).fetchone():
            return True
        if con.execute(
            "SELECT 1 FROM acks WHERE message_id = ? AND agent_id = ?", (msg_id, agent)
        ).fetchone():
            return True
        row = con.execute(
            "SELECT value FROM hub_state WHERE key = ?", (f"displayed:{agent}",)
        ).fetchone()
        try:
            return bool(row) and msg_id in json.loads(row["value"])
        except ValueError:
            return False
    finally:
        con.close()


def evidence(dir_: Path, now: datetime, lines: list[str], ok: bool) -> Path:
    dir_.mkdir(parents=True, exist_ok=True)
    path = dir_ / f"roundtrip-probe-{now.strftime('%Y-%m-%dT%H%M%SZ')}.txt"
    path.write_text("\n".join([f"RESULT: {'PASS' if ok else 'FAIL'}", *lines]) + "\n")
    return path


def probe(db: Path, hub: str, wait_s: float, dry: bool, out: Path) -> int:
    now = datetime.now(UTC)
    who, skipped = pick(db, now)
    print(f"selftest_weekly: probing {len(who)}: {' '.join(who) or '(nobody)'}")
    for a, why in skipped.items():
        print(f"selftest_weekly: skipped {a}: {why}")
    if dry or not who:
        return 0
    token = os.environ.get("HUB_TOKEN_SELFTEST", "")
    if not token:
        print("selftest_weekly: no HUB_TOKEN_SELFTEST", file=sys.stderr)
        return 2
    started = iso(now)
    sent = {a: send_dm(hub, token, a) for a in who}
    state = {a: ("sent" if r is not None else "send-failed") for a, r in sent.items()}
    deadline = time.time() + wait_s
    while time.time() < deadline and any(s == "sent" for s in state.values()):
        for a, s in state.items():
            if s != "sent":
                continue
            if answered(db, a, started):
                state[a] = "replied"
            elif read_by(db, a, str((sent[a] or {}).get("id") or "")):
                state[a] = "read"
        if any(s == "sent" for s in state.values()):
            time.sleep(5)
    lines = [
        f"{a} {'unread' if s == 'sent' else s}" for a, s in state.items()
    ]  # replied | read | unread | send-failed
    lines += [f"{a} skipped: {why}" for a, why in skipped.items()]
    ok = all(s in ("replied", "read") for s in state.values())
    path = evidence(out, datetime.now(UTC), lines, ok)
    print(f"selftest_weekly: {'PASS' if ok else 'FAIL'}; evidence {path.name}")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("busy", "probe"))
    ap.add_argument("--db", type=Path, default=DATA / "hub" / "hub.db")
    ap.add_argument("--hub-url", default=os.environ.get("HUB_URL", "http://127.0.0.1:8700"))
    ap.add_argument("--wait-s", type=float, default=600.0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--evidence-dir",
        type=Path,
        default=Path(os.environ.get("DRILL_EVIDENCE_DIR") or DATA / "drills"),
    )
    a = ap.parse_args()
    if a.cmd == "busy":
        # FAIL CLOSED: only an explicit positive answer (exit 3, the word `quiet`) lets the reboot drill run. Busy = 0; anything that
        # stops us from knowing (unreadable, locked or missing database, any crash) = 2: "cannot tell", which is not quiet.
        try:
            why = busy(a.db, datetime.now(UTC))
        except Exception as e:  # noqa: BLE001 (sqlite3.Error, OSError, a bad schema: all mean "cannot tell")
            print(f"cannot tell: {type(e).__name__}")
            return 2
        print(why or "quiet")
        return 0 if why else 3
    return probe(a.db, check_url(a.hub_url), a.wait_s, a.dry_run, a.evidence_dir)


if __name__ == "__main__":
    sys.exit(main())

"""PHASE 7: what repeats opens a card. No clock is faked: the self-test's posts and the job's note are dated back."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from scripts.breakit import copy, team
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row

HUB_TEAM = "agent-hub"  # the team the hub opens these cards for
LOOK_S = 420  # the hub looks at its start and every five minutes after


def _sql(c: copy.Copy, statement: str, args: tuple = ()) -> list:
    """On the copy's own database, never anybody else's."""
    con = sqlite3.connect(c.db, timeout=30)
    try:
        with con:
            return con.execute(statement, args).fetchall()
    finally:
        con.close()


def _hub(c: copy.Copy, cards: str) -> None:
    c.stop_job("hub")
    c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"), HUB_INCIDENT_CARDS=cards)
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError(f"the copy's hub did not come up with the rule set: {c.answer()[1]}")
    c.note_family("hub")


def _team(c: copy.Copy) -> None:
    """The hub's own team, set up as a live one is: its lead is an agent and can hold a card."""
    team.supervisor(c)
    if not team.run_states(c, HUB_TEAM):
        team.create(c, HUB_TEAM, "Agent Hub")
    if copy.wait_for(lambda: ("_run", "succeeded") in team.run_states(c, HUB_TEAM), 360, 3) is None:
        raise RuntimeError(
            f"the copy's hub team was not set up: {team.run_states(c, HUB_TEAM)[-3:]}"
        )
    if pid := team.server_pid(c):
        c.ledger.process(pid, "tmux server")
    c.note_family("team-supervisor")


def _held_by_the_lead(c: copy.Copy, part: str) -> bool:
    rows = _sql(c, "SELECT title FROM tasks WHERE team_id=? AND assignee_id=?", (HUB_TEAM, f"{HUB_TEAM}-lead-1"))  # fmt: skip
    return any(part in t for (t,) in rows)


def _cards(c: copy.Copy, part: str) -> list[str]:
    rows = _sql(c, "SELECT title FROM tasks WHERE team_id=? AND title LIKE 'Comes back:%'", (HUB_TEAM,))  # fmt: skip
    return [t for (t,) in rows if part in t]


def _would(c: copy.Copy, part: str) -> list[str]:
    rows = _sql(c, "SELECT title FROM incident_cards WHERE task_id IS NULL AND closed_at IS NULL")
    return [t for (t,) in rows if part in t]


def _repeats(c: copy.Copy, r: Result, make: Callable[[], None], part: str, cards: str) -> None:
    _team(c)
    _sql(c, "DELETE FROM incident_cards")  # each row starts with nothing opened
    make()
    t0 = time.time()
    _hub(c, cards)
    try:
        seen = copy.wait_for(
            lambda: bool(_cards(c, part) or (cards != "on" and _would(c, part))), LOOK_S, 5
        )
        time.sleep(5)  # a second card for the same fault would be there by now
        got, would = _cards(c, part), _would(c, part)
        r.detected = f"{time.time() - t0:.0f} s after the hub's start" if seen is not None else f"not within {LOOK_S} s"  # fmt: skip
        r.says = "; ".join(got) or (f"would open: {'; '.join(would)}" if would else "nothing")
        r.recovered = "by design: a person acts on the card"
        r.colour = GREEN if len(got) == 1 and _held_by_the_lead(c, part) else RED
        r.note = "green = one card for the hub's own team, held by its lead"
    finally:
        c.stop_job("hub")  # the next row starts a plain one


def _red_nights(c: copy.Copy, item: str) -> None:
    now = datetime.now(UTC)
    _sql(c, "INSERT OR IGNORE INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES ('selftest','sdk_worker','permanent','local',?)", (now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),))  # fmt: skip
    for ago in (2, 1, 0):
        at = now - timedelta(days=ago)
        _sql(
            c,
            "INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES (?,'room-ops','selftest',?,?)",
            (f"drill-{item}-{ago}", f"selftest {at:%Y-%m-%d %H:%M} UTC: FAIL (0/1) {item} FAIL", at.strftime("%Y-%m-%dT%H:%M:%S.000Z")),
        )  # fmt: skip


def _missed(c: copy.Copy, name: str) -> None:
    folder = c.data / "run" / "jobs"
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    note = {"name": name, "every_s": 26 * 3600, "first": now - 30 * 86400, "good": now - 6 * 86400}
    (folder / f"{name}.json").write_text(json.dumps(note))


@row(
    "selftest-red-3-nights",
    "selftest, drills, weekly probe",
    "a self-test line red three nights running",
)
def selftest_red(c: copy.Copy, r: Result) -> None:
    _repeats(c, r, lambda: _red_nights(c, "drill-red"), "drill-red", "on")


@row("backup-misses-3-days", "backups 03:15", "the backup job with no good end for six days")
def backup_misses(c: copy.Copy, r: Result) -> None:
    _repeats(c, r, lambda: _missed(c, "backup"), "the backup job", "on")


@row(
    "planted-incident-rule-off",
    "planted check",
    "a job just as late, with the card rule in practice: this row must turn red",
)
def planted(c: copy.Copy, r: Result) -> None:
    _repeats(c, r, lambda: _missed(c, "planted-job"), "planted-job", "")

"""PHASE 9: something gets slower. The days before are made up (dated back in the copy's measures.jsonl); the newest day is taken by
the real `ops measure` from the copy's hub with a planted wait in it."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import date, timedelta

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row
from scripts.breakit.rows_incidents import _sql, _team

SLOW_MS = 500  # over the floor of 300 ms for an answer
LOOK_S = 420


def _gets_slower(c: copy.Copy, r: Result, worse_cards: str) -> None:
    _team(c)
    if "selftest" not in c.tokens:
        c.make_token("selftest", "agent", "create", "selftest", "--kind", "sdk_worker", "--tier", "local", "--scopes", "hub:read,hub:send,hub:tasks")  # fmt: skip
    _sql(c, "DELETE FROM incident_cards")
    _sql(c, "DELETE FROM tasks WHERE title LIKE 'Got worse:%'")
    file = c.data / "measures.jsonl"
    days = [{"day": (date.today() - timedelta(days=ago)).isoformat(), "answers_ms": {"agents": SLOW_MS if ago <= 9 else 3}} for ago in range(40, 1, -1)]  # fmt: skip
    file.write_text("".join(json.dumps(d) + "\n" for d in days))
    c.stop_job("hub")
    c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"), DRILL_SLOW_MS=str(SLOW_MS), HUB_INCIDENT_CARDS="on", HUB_WORSE_CARDS=worse_cards)  # fmt: skip
    try:
        if copy.wait_for(c.ready, 240, 2) is None:
            raise RuntimeError(f"the copy's hub did not come up: {c.answer()[1]}")
        c.note_family("hub")
        env = c.env(MEASURE_HUB=f"http://127.0.0.1:{copy.HUB_PORT}", HUB_TOKEN_SELFTEST=c.tokens["selftest"])  # fmt: skip
        took = subprocess.run([sys.executable, "-m", "ops", "measure"], cwd=c.root, env=env, capture_output=True, text=True, timeout=300, check=False)  # fmt: skip
        if took.returncode:
            raise RuntimeError(f"ops measure failed: {took.stderr[-400:]}")
        measured = json.loads(file.read_text().splitlines()[-1])["answers_ms"]["agents"]
        t0 = time.time()
        # the hub looks at its start and every five minutes; this one started before the day was measured
        got = copy.wait_for(lambda: _sql(c, "SELECT title FROM incident_cards"), LOOK_S, 5)
        time.sleep(5)
        titles = [t for (t,) in _sql(c, "SELECT title FROM incident_cards")]
        cards = _sql(c, "SELECT title FROM tasks WHERE title LIKE 'Got worse:%'")
        r.detected = f"{time.time() - t0:.0f} s after the measurement" if got else f"not within {LOOK_S} s"  # fmt: skip
        r.recovered = "by design: a person acts on the card"
        r.says = f"measured {measured:.0f} ms; cards: {[t for (t,) in cards]}; would open or opened: {titles}"
        r.colour = GREEN if measured >= SLOW_MS and len(cards) == 1 else RED
        r.note = "green = one card"
    finally:
        file.unlink(missing_ok=True)
        c.stop_job("hub")


@row(
    "gets-slower",
    "selftest, drills, weekly probe",
    "one answer of the hub takes 500 ms longer, for days",
)
def gets_slower(c: copy.Copy, r: Result) -> None:
    _gets_slower(c, r, "on")


@row(
    "planted-worse-off",
    "planted check",
    "the same slow days with the got-worse switch off: this row must turn red",
)
def planted(c: copy.Copy, r: Result) -> None:
    _gets_slower(c, r, "")

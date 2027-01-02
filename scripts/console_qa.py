"""Repeatable browser QA of the Control Center console (TASK-075; the method of TASK-056).

    uv run python scripts/console_qa.py [--out DIR] [--browser PATH] [--no-click]    (or scripts/console-qa.sh, `make console-qa`)

Starts a DEV hub on a free loopback port with a throwaway database and a faked health probe, seeds fixtures (agents, rooms,
DMs, #ops alerts, goals, tasks, hidden/bidi characters), launches a headless Chromium-family browser (Edge, Chrome, Chromium)
on a throwaway profile over the DevTools protocol, logs in as the dev owner and visits every console page at 1440 and 390 px.
Per page it asserts: HTTP 200, no console errors / CSP violations / failed same-origin requests, no horizontal overflow at 390 px
and the key elements of that page; screenshots go to --out (default $SD/demo/console/qa-<time>/, else a temp dir). After the tour it clicks through the real flows with CDP mouse/keyboard input (TASK-078): Work (create goal and task, move it,
goal done -> confirm -> Cancel / Confirm, double-click Confirm), Channels (post with a mention, see it arrive over SSE), Agents (rotate
a token: shown once, gone on reload), Security (toggle off -> confirm -> on; the dev hub has none enabled). --no-click = tour only. Tears
everything down (hub, browser, profile, database). Exit 0 = all checks passed (or SKIP: no browser found), 1 = a check
failed, 2 = setup error. NEVER touches the production hub (:8700), its database or its tokens: it runs its own hub with an
explicit minimal environment, refuses port 8700 and a database outside its temp dir. Not part of `make check` (heavy)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import glob
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

warnings.filterwarnings(
    "ignore", message="connect\\(\\) must be used", category=DeprecationWarning
)  # websockets' sync client
REPO = Path(__file__).resolve().parents[1]
# HEADLESS-ORPHAN: a test browser of its own (Chrome for Testing, Playwright's Chromium) comes first: it has another bundle id than
# the browser Ayman uses, so a headless one left behind can never be taken for his app when he opens it. Edge/Chrome stay the fallback.
TEST_BROWSERS = (
    "/Applications/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    "~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
    "~/Library/Caches/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-mac*/chrome-headless-shell",
)
BROWSERS = (
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "microsoft-edge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome",
)  # fmt: skip
PROD_PORT = 8700
SIZES = (("desktop", 1440, 900, False), ("phone", 390, 844, True))


# The script finds things ONLY by their data-qa hook (never by wording, tags or layout, which change with every redesign);
# tests/console/test_qa_hooks.py fails `make check` when a hook named here is gone from the console.
def q(name: str, key: str | None = None) -> str:
    """The CSS selector of one hook; `key` picks one of several by its data-qa-id."""
    return f'[data-qa="{name}"]' + ("" if key is None else f'[data-qa-id="{key}"]')


# (name, path, selectors that must exist, seeded data that must appear [lower-cased]: never the console's own wording)
PAGES: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("overview", "/dashboard", (q("statusbar"), q("home"), q("home-command"), q("home-cards"), q("plan-meter"), q("plan-last")), ()),
    ("agents", "/dashboard/agents", (q("agent-groups"), q("agent-details", "cc-mini-dev")), ("cc-mini-dev",)),
    ("team", "/dashboard/agents/teams/qa-team", (q("team-chart"),), ()),
    ("work-team", "/dashboard/work/teams/qa-team", (q("msgp-head"),), ()),
    ("work", "/dashboard/work", (q("work-directives"), q("work-teams"), q("loose"), q("loose-task")), ("another unfiled",)),
    ("channels", "/dashboard/channels", (q("rooms"), q("room-link", "room-general")), ()),
    ("room", "/dashboard/channels/room-general", (q("feed"), q("post-form")), ("console qa started",)),
    ("brain", "/dashboard/brain", (q("brain"),), ()),
    ("rules", "/dashboard/rules", (q("rules-home"), q("mode-pill"), q("preset", "overnight-build"), q("rules-nav"), q("rules-table"), q("rules-state")), ()),
    ("rules-layer", "/dashboard/rules?item=default&layer=agent:mini-worker", (q("rules-who"), q("rules-inherited-row"), q("rules-add"), q("rule-applies")), ()),
    ("rules-schedule", "/dashboard/rules?item=overnight-build", (q("rules-days"), q("rules-when"), q("rules-switch"), q("rules-duplicate")), ()),
    ("rules-always", "/dashboard/rules?item=always", (q("rules-floors"),), ()),
    ("rules-exceptions", "/dashboard/rules?item=exceptions", (q("rules-exceptions"),), ()),
    ("rules-violations", "/dashboard/rules?item=violations", (q("violation-group"),), ()),
    ("security", "/dashboard/security", (q("toggles"),), ()),
    ("setup", "/dashboard/setup", (q("setup-intro"), q("setup")), ()),
    ("activity", "/dashboard/activity", (), ()),
)  # fmt: skip
AGENTS = (  # id, kind, tier, machine
    ("cc-mini-dev", "claude_code", "local", "mini"),
    ("mini-worker", "sdk_worker", "local", "mini"),
    ("cc-macbook-dev", "claude_code", "local", "macbook"),
    ("spectre", "spectre", "public", None),
    ("cloud-claude", "claude_app", "public", None),
)


# Where to click, once a click there would arrive. A click sent too early is lost without a trace: before a new page's first
# frame, while one page cross-fades into the next (@view-transition), or while a drawer is still sliding in, it lands on <html>
# (CONSOLE-QA-FLAKES). So: a frame has been drawn, no transition or animation of the element or what holds it is still to end (one
# waiting out its delay holds still too; endless ones are not waited for), it has held still for a frame, and the point is its own.
FIND_JS = """(async () => {
  const sel = %s, text = %s;
  const frame = () => new Promise(done => requestAnimationFrame(() => done()));
  const find = () => [...document.querySelectorAll(sel)].find(
    x => x.getClientRects().length && x.checkVisibility() && (!text || x.textContent.includes(text)));
  await frame(); await frame();
  const moving = e => {
    for (let n = e; n; n = n.parentElement)
      if (n.getAnimations().some(a => a.playState === 'running' && a.effect.getComputedTiming().endTime !== Infinity)) return true;
    return false;
  };
  const end = performance.now() + 5000;
  let seen = '';
  while (true) {
    const e = find();
    if (!e) return null;
    e.scrollIntoView({block: 'center', behavior: 'instant'});
    const a = e.getBoundingClientRect();
    await frame();
    const r = e.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
    const hit = document.elementFromPoint(x, y), label = hit && hit.closest('label');
    const busy = moving(e);
    if (!busy && a.x === r.x && a.y === r.y && hit && (e.contains(hit) || (label && label.control === e))) return [x, y];
    seen = busy ? 'its own animation' : hit ? hit.tagName + '.' + hit.getAttribute('class') : 'nothing';
    if (performance.now() > end) return seen;
    await frame();
  }
})()"""
SELECT_JS = """(() => {
  const sel = %s, label = %s, within = %s;
  const s = [...document.querySelectorAll(sel)].find(
    x => !within || (x.parentElement && x.parentElement.textContent.includes(within)));
  const o = s && [...s.options].find(x => x.text.trim() === label || x.value === label);
  if (!o) return false;
  s.value = o.value;
  s.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
})()"""


class QaError(Exception):
    """A setup problem (exit 2)."""


class QaSkip(Exception):
    """A click-through step that cannot test what it is named for here: reported as SKIP, never as ok."""


LOAD_S = 60.0  # how long ONE thing may take to be there: a condition wait, so nothing is slower when the host is quiet; the Mini runs a
# make check, ULM and Jarvis at once (FLAKE: 8 s / 15 s / 20 s caps and fixed pumps failed browser tests under load)


class QaDeadline(Exception):
    """The overall click-through budget is used up: the remaining steps are not started."""


# ------------------------------------------------------------------------------------------------ small helpers
def _installed_test_browsers() -> list[str]:
    """TEST_BROWSERS that exist (globs expanded, newest version first)."""
    found: list[str] = []
    for pat in TEST_BROWSERS:
        pat = os.path.expanduser(pat)
        found += sorted(glob.glob(pat), reverse=True)
    return found


def find_browser(
    explicit: str | None = None,
    env: dict[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """A Chromium-family executable: --browser, $CONSOLE_QA_BROWSER, then the usual macOS/Linux names."""
    env = os.environ if env is None else env
    for cand in (explicit, env.get("CONSOLE_QA_BROWSER"), *_installed_test_browsers(), *BROWSERS):
        if not cand:
            continue
        p = cand if os.sep in cand else which(cand)
        if p and Path(p).is_file() and os.access(p, os.X_OK):
            return p
    return None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def clean_env(extra: dict[str, str]) -> dict[str, str]:
    """An explicit minimal environment for the dev hub / CLI: nothing from the caller's HUB_* (no prod token, URL or DB)."""
    keep = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "LANG", "TMPDIR", "UV_CACHE_DIR", "VIRTUAL_ENV")
        if k in os.environ
    }
    return {**keep, **extra}


def wait_for(fn: Callable[[], Any], timeout: float, what: str, every: float = 0.25) -> Any:
    end = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < end:
        try:
            got = fn()
            if got:
                return got
        except Exception as e:  # noqa: BLE001 - polling a process that is still starting
            last = e
        time.sleep(every)
    raise QaError(f"timed out waiting for {what}" + (f" ({type(last).__name__})" if last else ""))


# ------------------------------------------------------------------------------------------------ the dev hub
HUB_SNIPPET = """
import os, sys, uvicorn
from pathlib import Path
db, port, tmp = os.environ["HUB_DB_PATH"], int(sys.argv[1]), Path(sys.argv[2]).resolve()
assert Path(db).resolve().is_relative_to(tmp) and port != 8700, "refusing: not a throwaway dev hub"
from hub.app import create_app
from hub.config import Settings
# _env_file=None: Settings would otherwise read the repo's .env (cwd) and a HUB_* line there (HUB_PUBLIC_ENABLED,
# HUB_BRAIN_MCP_URL, ...) would reach this throwaway hub: a public app on the prod port, calls to the prod brain
app = create_app(Settings(_env_file=None, db_path=db, port=port, reaper_interval_s=0, wake_enabled=False))
app.state.console_probe = lambda: {"neo4j": (True, "bolt"), "brain-indexer": (False, "down"), "hub": (True, "ok")}
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
"""


def hub_cli(tmp: Path, db: Path, *args: str) -> str:
    r = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "hub", *args, "--db", str(db)], cwd=REPO, capture_output=True, text=True, timeout=60,
        env=clean_env({"PYTHONPATH": str(REPO)}), check=False,
    )  # fmt: skip
    m = re.search(r"(ahk_[A-Za-z0-9_-]+)", r.stdout)
    if r.returncode != 0 or not m:
        raise QaError(
            f"hub {' '.join(args[:2])} failed: {(r.stderr or r.stdout)[-200:]}".replace("\n", " ")
        )
    return m.group(1)


def start_hub(tmp: Path, db: Path, port: int) -> subprocess.Popen[bytes]:
    log = open(tmp / "hub.log", "wb")  # noqa: SIM115 - closed with the process
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HUB_SNIPPET, str(port), str(tmp)], cwd=REPO, stdout=log, stderr=log,
        env=clean_env({"PYTHONPATH": str(REPO), "HUB_DB_PATH": str(db), "HUB_ROLES": "1", "HUB_QUOTA_AWARE": "1"}),  # the drawer's Roles card, the plan meter
    )  # fmt: skip


# ------------------------------------------------------------------------------------------------ fixtures
def seed(base: str, db_path: Path, owner: str, tokens: dict[str, str]) -> None:
    """The TASK-056 fixtures: presence, rooms/DMs (one unread), #ops alerts, goals + tasks, hidden/bidi/tag characters."""
    import httpx

    def hdr(t: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {t}"}

    c = httpx.Client(base_url=base, timeout=10)
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    now = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"

    def post(tok: str, room: str, body: str) -> dict[str, Any]:
        r = c.post(f"/v1/rooms/{room}/messages", headers=hdr(tok), json={"body": body})
        r.raise_for_status()
        return r.json()

    for a, st, task in (("cc-mini-dev", "busy", "TASK-056 visual QA of the Control Center"), ("mini-worker", "idle", None),
                        ("cc-macbook-dev", "idle", None), ("spectre", "idle", None), ("cloud-claude", "away", "claude.ai connector")):  # fmt: skip
        db.execute(
            f"INSERT INTO presence(agent_id,status,task,heartbeat_at,connected) VALUES (?,?,?,{now},1) ON CONFLICT(agent_id) "
            "DO UPDATE SET status=excluded.status,task=excluded.task,heartbeat_at=excluded.heartbeat_at,connected=1",
            (a, st, task),
        )
    db.execute("UPDATE presence SET task=? WHERE agent_id='cc-macbook-dev'", ("idle‮ hidden-bidi",))
    for a in ("cc-mini-dev", "mini-worker", "cc-macbook-dev", "spectre"):
        db.execute(
            f"INSERT OR IGNORE INTO members(room_id,agent_id,role,joined_at,notify) VALUES ('room-general',?,'member',{now},'all')",
            (a,),
        )
    db.commit()
    post(
        tokens["cc-mini-dev"],
        "%23general",
        "Console QA started. <script>alert('x')</script> should be inert text.",
    )
    post(
        tokens["spectre"],
        "%23general",
        "hey team \U000e0041\U000e0042 tag chars and a zero​width and bidi ‮evil",
    )
    post(tokens["mini-worker"], "%23general", "Long message: " + "lorem ipsum dolor sit amet " * 30)
    post(owner, "%23general", "ayman here, posting from the REST API")
    for room, a, b, creator, poster, text in (
        ("dm:ayman:cc-mini-dev", "ayman", "cc-mini-dev", "ayman", "cc-mini-dev", "Can you review the console pages when you are back?"),
        ("dm:cc-macbook-dev:cc-mini-dev", "cc-macbook-dev", "cc-mini-dev", "cc-mini-dev", "cc-macbook-dev", "syncing branches, nothing for Ayman"),
    ):  # fmt: skip
        db.execute(
            f"INSERT OR IGNORE INTO rooms(id,name,kind,created_by,created_at,post_policy,invite_policy) VALUES (?,NULL,'dm',?,{now},'all','admins')",
            (room, creator),
        )
        for who in (a, b):
            db.execute(
                f"INSERT OR IGNORE INTO members(room_id,agent_id,role,joined_at,notify,last_read_seq) VALUES (?,?,'member',{now},'all',0)",
                (room, who),
            )
        db.commit()
        post(tokens[poster], room, text)
    for i, (body, alert) in enumerate((
        ("Public exposure check FAILED: something other than the public app may be published. Run the check on the Mini.", "public_exposure_failed"),
        ("Token rotation due: the hub token of agent 'mini-worker' is 95 days old (limit 90).", "token-rotation:mini-worker"),
        ("Public exposure check recovered: only the public app is published again.", "public_exposure_recovered"),
        ("Loop breaker: room #general reached hop 8. " + "x" * 600, "hop_limit"),
    )):  # fmt: skip
        db.execute(
            f"INSERT INTO messages(id,room_id,sender_id,kind,body,data,created_at) VALUES (?,'room-ops','system','system',?,?,{now})",
            (f"01QAOPS{i:019d}", body, json.dumps({"alert": alert})),
        )
    db.commit()

    def goal(title: str, why: str, date: str | None = None) -> str:
        r = c.post(
            "/v1/goals", headers=hdr(owner), json={"title": title, "why": why, "target_date": date}
        )
        r.raise_for_status()
        return str(r.json()["id"])

    g1 = goal(
        "Ship agent-infra v1",
        "One hub every agent talks through until the Definition of done holds.",
        "2026-12-15",
    )
    g2 = goal("Control Center (CC-1..CC-6)", "One place to see and steer everything.")
    g3 = goal("Spring semester admin", "Dentist <b>bold</b> and forms.")
    for title, state, assignee, gid in (
        ("Write the runbook", "completed", "cc-mini-dev", g1), ("Red-team Spectre", "completed", "mini-worker", g1),
        ("Drills restore order", "working", "cc-mini-dev", g1), ("Public endpoint review", "input_required", "spectre", g1),
        ("Work page", "working", "cc-mini-dev", g2), ("Brain page <i>stats</i>", "submitted", None, g2),
        ("Security page", "failed", "mini-worker", g2), ("Book dentist", "submitted", None, g3),
        ("Unfiled loose task ‮bidi", "submitted", None, None), ("Another unfiled", "working", "cc-macbook-dev", None),
    ):  # fmt: skip
        mid = post(tokens["cc-mini-dev"], "%23general", f"{title}\n\nspec for {title}")["id"]
        db.execute(
            "UPDATE messages SET kind='task', data=? WHERE id=?",
            (json.dumps({"task": {"title": title, "spec": "s", "inputs": []}}), mid),
        )
        db.execute(
            f"INSERT INTO tasks(message_id,state,assignee_id,updated_at) VALUES (?,?,?,{now})",
            (mid, state, assignee),
        )
        db.commit()
        if gid:
            c.put(f"/v1/goals/{gid}/tasks/{mid}", headers=hdr(owner)).raise_for_status()
    # PLAN-METER: a fresh reading (22 % of the 5 h, 60 % of a week that is half gone) and a few days of points
    in_secs = "strftime('%Y-%m-%dT%H:%M:%fZ','now',?)"
    db.execute(
        "INSERT INTO agent_usage(agent_id,five_hour_pct,five_hour_resets_at,seven_day_pct,seven_day_resets_at,captured_at)"
        f" VALUES ('cc-mini-dev',22,{in_secs},60,{in_secs},{now})",
        ("+3 hours", "+84 hours"),
    )
    # PLAN-LAST-KNOWN: a second account that stopped reporting 2 h ago; its 5-hour window has reset since
    ago = "strftime('%Y-%m-%dT%H:%M:%fZ','now','-2 hours')"
    db.execute(
        "INSERT INTO agent_usage(agent_id,account,five_hour_pct,five_hour_resets_at,seven_day_pct,seven_day_resets_at,captured_at)"
        f" VALUES ('mini-worker','work',91,{in_secs},47,{in_secs},{ago})",
        ("-1 hours", "+60 hours"),
    )
    for hours, used in ((-80, 4), (-70, 12), (-52, 22), (-40, 30), (-28, 41), (-14, 50), (-1, 60)):
        db.execute(
            "INSERT INTO plan_readings(account,bucket,at,five_hour_pct,seven_day_pct)"
            f" VALUES ('main',{in_secs},{in_secs},20,?)",
            (f"{hours} hours", f"{hours} hours", used),
        )
    # TEAMS-ANY-MACHINE: the MacBook's supervisor reported 10 minutes ago (the laptop is closed) and a running team lives there
    db.execute(
        "INSERT INTO machines(host, last_report_at, metrics) VALUES ('macbook', strftime('%Y-%m-%dT%H:%M:%fZ','now','-10 minutes'), '{}')"
    )
    db.execute(
        "INSERT INTO teams(id,name,host,status,home_dir,created_at,updated_at) "
        f"VALUES ('mac-team','MacBook team','macbook','running','/tmp/mac-team',{now},{now})"
    )
    # R8: a team with a lead and an engineer, for the rules layer tree (mini-worker stays in no team)
    db.execute(
        "INSERT INTO teams(id,name,host,status,home_dir,created_at,updated_at) "
        f"VALUES ('qa-team','QA team','mini','running','/tmp/qa-team',{now},{now})"
    )
    # TEAM-CONTROLS: set up by a host as far as the hub knows, so it has Pause/Stop/Archive/Delete (no supervisor runs here)
    for state in ("requested", "succeeded"):
        db.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) "
            f"VALUES ('qa-create-{state}','qa-team','qa-create','create','_run','{state}','{{}}',{now})"
        )
    # The team has no lead and no room, so its page opens the FIRST member's thread. The position says who that is: left to
    # added_at, a clock tick between the two rows made it the other one (FEED-TWO-ROWS: a chat of 2 rows where 45 were filled).
    for position, (agent, role) in enumerate((("cc-macbook-dev", "engineer"), ("cc-mini-dev", "lead"))):  # fmt: skip
        db.execute(
            "INSERT INTO team_members(team_id,agent_id,role_title,role_key,model,position,added_at) "
            f"VALUES ('qa-team',?,?,?,'m',?,{now})",
            (agent, role.title(), role, position),
        )
    # UI-POLISH: two of the goals are directives, so Work > Directives shows its cards (one with progress, one without tasks)
    db.execute(
        "UPDATE goals SET definition_of_done='merged', team_id='qa-team' WHERE id IN (?,?)",
        (g1, g2),
    )
    # UI-POLISH: held roles (chips in the drawer) and one it could be given (a suggestion)
    for role, agent in (("reviewer", "cc-mini-dev"), ("scribe", "mini-worker")):
        db.execute(f"INSERT OR IGNORE INTO roles(name, created_at) VALUES (?,{now})", (role,))
        db.execute(
            f"INSERT INTO role_holders(role,agent_id,added_by,added_at) VALUES (?,?,'ayman',{now})",
            (role, agent),
        )
    db.commit()
    needs_seed(db, post, owner, tokens, now)
    db.close()
    # R3: a mode switched on by hand (the top-bar pill), one exception and one violation
    c.post(
        "/v1/rules/activate",
        headers=hdr(owner),
        json={"ruleset": "overnight-build", "target": "all"},
    ).raise_for_status()
    c.post("/v1/rules/rulesets/default/rules", headers=hdr(owner), json={"scope_kind": "agent", "scope_id": "mini-worker",
           "rule_key": "compact_at_pct", "value": 40, "note": "small context"}).raise_for_status()  # fmt: skip
    c.post("/v1/rules/violations", headers=hdr(tokens["cc-mini-dev"]),
           json={"rule_key": "no_subagents", "detail": "Agent call refused <b>bold</b>"}).raise_for_status()  # fmt: skip


def needs_seed(db: Any, post: Any, owner: str, tokens: dict[str, str], now: str) -> None:
    """NEEDS-YOU: one card of each kind waiting for the owner (Do, Answer with numbered asks, Review)."""
    cards = (
        ("Create the uptime check", "input_required", "cc-mini-dev", "needs a sign-up only you can do", "s"),
        ("Phase 0: three things only you know", "input_required", "cc-macbook-dev", "cannot start without these",
         "1. Is Xcode installed?\n2. Apple developer team?\n3. Test phone number?"),
        ("Review the outreach package <b>bold</b>", "review", "cc-macbook-dev", None, "42 tests pass; it needs your OK."),
    )  # fmt: skip
    for i, (title, state, who, reason, spec) in enumerate(cards):
        by = owner if state == "review" else tokens[who]
        mid = post(by, "%23general", f"{title}\n\n{spec}")["id"]
        db.execute(
            "UPDATE messages SET kind='task', data=? WHERE id=?",
            (json.dumps({"task": {"title": title, "spec": spec}}), mid),
        )
        db.execute(
            f"INSERT INTO tasks(message_id,state,assignee_id,team_id,title,updated_at) VALUES (?,?,?,'qa-team',?,{now})",
            (mid, state, who, title),
        )
        if reason:
            db.execute(
                "INSERT INTO task_blockers(id,task_id,on_kind,on_id,reason,created_by,created_at)"
                f" VALUES (?,?,'owner','ayman',?,?,{now})",
                (f"01QABLOCK{i:017d}", mid, reason, who),
            )
        db.commit()


FADED_JS = """new Promise(done => {
  const fading = () => CSS.supports('selector(:active-view-transition)') && document.documentElement.matches(':active-view-transition');
  const look = () => document.readyState === 'complete' && !fading() ? done(1) : setTimeout(look, 20);
  requestAnimationFrame(() => requestAnimationFrame(look)); setTimeout(() => done(0), 2000);
})"""


# ------------------------------------------------------------------------------------------------ the browser
# What the page itself got and did, kept in the page so that a wait that times out can say it: a lost press left no trace at all.
TRAIL_JS = """(() => { let store = null; try { store = sessionStorage; } catch (no) { return; }
  const L = x => { const log = JSON.parse(store.getItem('__qa_log') || '[]'); log.push(Math.round(performance.timeOrigin + performance.now()) % 1000000 + ' ' + x); while (log.length > 60) log.shift(); store.setItem('__qa_log', JSON.stringify(log)); };
  L('new page ' + location.pathname + location.search + ' (' + ((performance.getEntriesByType('navigation')[0] || {}).type || '?') + ')');
  const who = e => e ? (e.id ? '#' + e.id : (e.tagName || 'window').toLowerCase()) : 'nothing';
  addEventListener('keydown', e => L('key ' + e.key + (e.repeat ? ' (held)' : '') + ' on ' + who(e.target)), true);
  addEventListener('pointerdown', e => L('press on ' + who(e.target)), true);
  addEventListener('focusin', e => L('focus ' + who(e.target)), true);
  addEventListener('DOMContentLoaded', () => L('page ready ' + location.pathname));
  addEventListener('pagehide', () => L('page left'));
  addEventListener('htmx:beforeRequest', e => { if (e.detail.requestConfig.verb !== 'get') L('asks ' + e.detail.pathInfo.requestPath); });
  addEventListener('htmx:afterRequest', e => { if (e.detail.requestConfig.verb !== 'get') L('answered ' + e.detail.xhr.status); });
})();"""


class Page:
    """A tiny synchronous CDP client for one tab of a headless browser on a debugging port."""

    def __init__(self, port: int) -> None:
        from websockets.sync.client import connect

        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")  # noqa: S310
        target = json.load(urllib.request.urlopen(req, timeout=10))  # noqa: S310
        self.ws = connect(target["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024)
        self._id = 0
        self.problems: list[
            str
        ] = []  # console errors, exceptions, CSP violations, failed same-origin requests
        self.origin = ""
        self.navigations: list[str] = []
        for m in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
            self.send(m)
        self.send("Page.addScriptToEvaluateOnNewDocument", source=TRAIL_JS)

    def trail(self) -> str:
        """The end of the page's own record, where the keyboard is, and who asked for each load."""
        return str(self.navigations[-6:]) + " " + str(self.js("JSON.stringify({at: location.pathname, focus: document.activeElement && (document.activeElement.id || document.activeElement.tagName), trail: JSON.parse(sessionStorage.getItem('__qa_log') || '[]').slice(-25)}) "))  # fmt: skip

    def send(self, method: str, **params: Any) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv(timeout=30))
            if m.get("id") == mid:
                if "error" in m:
                    raise QaError(f"{method}: {m['error']}")
                return dict(m.get("result", {}))
            self._event(m)

    def _event(self, m: dict[str, Any]) -> None:
        meth, p = m.get("method", ""), m.get("params", {})
        if (
            meth == "Page.frameRequestedNavigation"
        ):  # a load the PAGE asked for (a script, a form, a header)
            self.navigations.append(f"{p['reason']} {p['url'][len(self.origin) :][:60]}")
        if meth == "Runtime.consoleAPICalled" and p["type"] in ("error", "assert"):
            self.problems.append(
                "console."
                + p["type"]
                + ": "
                + " ".join(str(a.get("value", a.get("description", ""))) for a in p["args"])[:200]
            )
        elif meth == "Runtime.exceptionThrown":
            d = p["exceptionDetails"]
            self.problems.append(
                "exception: " + str(d.get("exception", {}).get("description", d["text"]))[:200]
            )
        elif meth == "Log.entryAdded" and p["entry"]["level"] == "error":
            e = p["entry"]
            if not e.get("url", "").endswith(
                "favicon.ico"
            ):  # CSP violations and failed loads arrive here
                self.problems.append("log.error: " + e["text"][:160] + " " + e.get("url", "")[:80])
        elif meth == "Network.responseReceived" and p["response"]["status"] >= 400:
            u = p["response"]["url"]
            if u.startswith(self.origin) and not u.endswith("favicon.ico"):
                self.problems.append(f"http {p['response']['status']} {u[:100]}")
        elif meth == "Page.javascriptDialogOpening":
            self.problems.append("dialog: " + p["message"][:80])
            self.ws.send(
                json.dumps(
                    {
                        "id": 10_000_000 + self._id,
                        "method": "Page.handleJavaScriptDialog",
                        "params": {"accept": True},
                    }
                )
            )

    def pump(self, secs: float) -> None:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            try:
                self._event(json.loads(self.ws.recv(timeout=0.2)))
            except TimeoutError:
                pass

    def js(self, expr: str) -> Any:
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            self.problems.append("eval: " + str(r["exceptionDetails"])[:160])
        return r.get("result", {}).get("value")

    def mark_document(self) -> None:
        """Stamp the document that is showing now: the NEW one (after a navigation, a form submit) is the first that lacks the stamp.
        `document.readyState` alone says "complete" for the OLD page in the instant after a navigation starts, which on a loaded
        host is long enough to read the old page, or nothing, as if it were the new one (FLAKE: the tab bar of the new page 'null')."""
        self.js("window.__qa_old = 1")

    def wait_new_document(self, what: str, timeout: float = LOAD_S) -> None:
        wait_for(
            lambda: self.js("typeof window.__qa_old === 'undefined' && document.readyState === 'complete'"),
            timeout, what, every=0.1,
        )  # fmt: skip

    def goto(self, url: str, settle: float = 1.2) -> None:
        self.mark_document()
        self.navigations.append(f"goto {url[len(self.origin) :][:60]}")
        self.send("Page.navigate", url=url)
        self.wait_new_document(f"{url} to load")
        self.pump(settle)  # htmx fragments, SSE connect

    def size(self, w: int, h: int, mobile: bool) -> None:
        """Not while one page still cross-fades into the next: a new size ends the fade, and the browser reports that as an exception of
        the page (InvalidStateError: Transition was aborted). A person cannot resize within those 0.14 s; a script can."""
        self.js(FADED_JS)
        self.send(
            "Emulation.setDeviceMetricsOverride",
            width=w,
            height=h,
            deviceScaleFactor=1,
            mobile=mobile,
        )

    def shot(self, path: Path) -> None:
        r = self.send("Page.captureScreenshot", format="png", captureBeyondViewport=True)
        path.write_bytes(base64.b64decode(r["data"]))

    def click(self, sel: str, text: str | None = None, count: int = 1) -> None:
        """A REAL mouse click (CDP Input events) at the centre of the first visible element matching `sel`
        (and containing `text`), once the click would arrive (FIND_JS). count=2 sends a double-click (two press/release pairs, clickCount 1 then 2)."""
        pos = self.js(FIND_JS % (json.dumps(sel), json.dumps(text)))
        if not pos:
            raise QaError(f"nothing to click: {sel}" + (f" with text {text!r}" if text else ""))
        if isinstance(pos, str):
            raise QaError(
                f"a click on {sel} would not arrive: {pos} is in the way, or it never held still"
            )
        x, y = pos
        self.send("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        for n in range(1, count + 1):
            for kind in ("mousePressed", "mouseReleased"):
                self.send(
                    "Input.dispatchMouseEvent", type=kind, x=x, y=y, button="left", clickCount=n
                )

    def type_text(self, sel: str, text: str) -> None:
        """Focus the field with a real click, then insert the text as typed input (fires input events)."""
        self.click(sel)
        self.send("Input.insertText", text=text)

    def select_option(self, sel: str, label: str, within: str | None = None) -> None:
        """Choose the option labelled `label` of a <select>. The OS popup of a native <select> cannot be driven in a
        headless browser, so this sets the value and dispatches the same `change` event the user's choice would."""
        ok = self.js(SELECT_JS % (json.dumps(sel), json.dumps(label), json.dumps(within)))
        if not ok:
            raise QaError(
                f"no <select> {sel} with option {label!r}" + (f" in {within!r}" if within else "")
            )

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.ws.close()


def browser_args(exe: str, prof: Path, port: int) -> list[str]:
    """DISK-LEAK: without the two --disable flags every launch runs Edge's component updater, which unpacks ~150 MB into a
    new temp folder that a killed browser never removes."""
    return [exe, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={prof}", "--no-first-run",
            "--no-default-browser-check", "--disable-gpu", "--disable-extensions", "--disable-sync",
            "--disable-component-update", "--disable-background-networking", "about:blank"]  # fmt: skip


def start_browser(exe: str, tmp: Path, port: int) -> subprocess.Popen[bytes]:
    prof = tmp / "profile"
    prof.mkdir()
    log = open(tmp / "browser.log", "wb")  # noqa: SIM115
    scratch = (
        tmp / "browser-tmp"
    )  # DISK-LEAK: the browser's own temp folders land here and go with the test's folder
    scratch.mkdir(exist_ok=True)
    return subprocess.Popen(  # noqa: S603
        browser_args(exe, prof, port),
        stdout=log, stderr=log, stdin=subprocess.DEVNULL, env={**os.environ, "TMPDIR": str(scratch)},
    )  # fmt: skip


def browser_port(tmp: Path, proc: subprocess.Popen[bytes], timeout: float = LOAD_S) -> int:
    """The debugging port a browser started with `--remote-debugging-port=0` picked: it writes it to <profile>/DevToolsActivePort.
    A port chosen beforehand (free_port) and handed over can be taken by another test's browser in between, and then this one drives
    THAT browser (FLAKE: the team-panel feed never appeared in a run of 12 parallel workers); the browser's own choice cannot collide."""
    file = tmp / "profile" / "DevToolsActivePort"

    def read() -> int | None:
        if proc.poll() is not None:
            raise QaError(
                f"the browser exited ({proc.returncode}) before it opened a debugging port"
            )
        try:
            return int(file.read_text().split()[0])
        except (OSError, ValueError, IndexError):
            return None

    return int(wait_for(read, timeout, "the browser's debugging port", every=0.1))


def start_hub_free(tmp: Path, db: Path, attempts: int = 5) -> tuple[subprocess.Popen[bytes], int]:
    """A throwaway dev hub on a free port, one that is OURS: the port is picked before the hub binds it, so another test may take it
    in between; then our hub exits (address in use) while theirs answers /healthz. So the health wait also needs our process alive."""
    last = ""
    for _ in range(attempts):
        port = free_port()
        if port == PROD_PORT:
            continue
        proc = start_hub(tmp, db, port)

        def ours(p: subprocess.Popen[bytes] = proc, n: int = port) -> bool:
            return (
                p.poll() is None
                and urllib.request.urlopen(f"http://127.0.0.1:{n}/healthz", timeout=2).status == 200
            )

        try:
            wait_for(ours, 60, "the hub", every=0.25)
            time.sleep(0.3)
            if proc.poll() is None:
                return proc, port
        except QaError as e:
            last = str(e)
        stop(proc)
    raise QaError(f"no throwaway hub came up in {attempts} tries ({last})")


def stop(proc: subprocess.Popen[bytes] | None, grace: float = 8.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


# ------------------------------------------------------------------------------------------------ the checks
@dataclass
class Check:
    page: str
    size: str
    problems: list[str] = field(default_factory=list)
    note: str = ""  # what was observed, for a PASS row ("second click swallowed")
    skipped: bool = (
        False  # the step could not test what it is named for (shown as SKIP, never as ok)
    )

    @property
    def ok(self) -> bool:
        return not self.problems


def check_page(
    p: Any,
    base: str,
    spec: tuple[str, str, tuple[str, ...], tuple[str, ...]],
    size: tuple[str, int, int, bool],
    out: Path | None,
) -> Check:
    """Visit one page at one size and collect every problem. `p` is a Page (or a fake in the tests)."""
    name, path, selectors, texts = spec
    label, w, h, mobile = size
    res = Check(name, label)
    p.size(w, h, mobile)
    p.problems.clear()
    p.goto(base + path)
    status = p.js("(performance.getEntriesByType('navigation')[0]||{}).responseStatus")
    if status != 200:
        res.problems.append(f"HTTP {status}, expected 200")
    where = p.js("location.pathname")
    if not str(where).startswith(path.split("?")[0]):
        res.problems.append(f"ended on {where} (login lost?)")
    for sel in selectors:
        if not p.js(f"!!document.querySelector({json.dumps(sel)})"):
            res.problems.append(f"missing element {sel}")
    # AGENTS-FOLD: the machine groups arrive closed (fold_steps checks that); open them to read what is in them
    if name == "agents":
        p.js(f"document.querySelectorAll({json.dumps(q('device'))}).forEach(d => d.open = true)")
    body = str(p.js("document.body ? document.body.innerText.toLowerCase() : ''") or "")
    for t in texts:
        if t not in body:
            res.problems.append(f"missing text {t!r}")
    if not p.js("(document.title||'').trim().length>0"):
        res.problems.append("empty <title>")
    sw, iw = p.js("[document.documentElement.scrollWidth, window.innerWidth]")
    # (phone emulation widens innerWidth to fit content that overflows, so every page is held to the width asked for)
    if label == "phone" and sw > min(iw, w):
        res.problems.append(f"horizontal overflow at {min(iw, w)}px: content is {sw}px wide")
    res.problems += list(dict.fromkeys(p.problems))
    if out is not None:
        p.shot(out / f"{name}-{label}.png")
    return res


def nav_links(p: Any, base: str) -> list[str]:
    """Every console nav link (so a page added to the nav is visited too, with the generic checks)."""
    p.goto(base + "/dashboard", 0.5)
    got = p.js("[...document.querySelectorAll('nav.nav a')].map(a => a.getAttribute('href'))") or []
    return [str(x) for x in got if str(x).startswith("/dashboard")]


def login(p: Any, base: str, token: str) -> None:
    p.goto(base + "/dashboard/login", 0.3)
    p.js(
        "window.__qa_old = 1"
    )  # the page the form leaves; the landing page is the first without it
    p.js(
        f"document.querySelector('input[name=token]').value = {json.dumps(token)}; document.querySelector('form').submit()"
    )
    wait_for(
        lambda: p.js(
            "location.pathname === '/dashboard' && typeof window.__qa_old === 'undefined' && document.readyState === 'complete'"
        ),
        LOAD_S,
        "the login to land on /dashboard",
    )
    p.pump(0.5)


def tour(p: Any, base: str, token: str, out: Path | None, pages: tuple = PAGES) -> list[Check]:
    login(p, base, token)
    results: list[Check] = []
    known = {s[1] for s in pages}
    extra = [
        ("nav:" + h.strip("/").split("/")[-1], h, (), ())
        for h in nav_links(p, base)
        if h not in known
    ]
    for size in SIZES:
        for spec in (*pages, *extra):
            results.append(check_page(p, base, spec, size, out))
    return results


def render(results: list[Check]) -> str:
    lines = [f"{'page':<30}{'size':<9}result"]
    for r in results:
        lines.append(
            f"{r.page:<30}{r.size:<9}"
            + (
                (("SKIP" if r.skipped else "ok") + (f" ({r.note})" if r.note else ""))
                if r.ok
                else "FAIL: " + "; ".join(r.problems)
            )
        )
    bad = sum(not r.ok for r in results)
    skipped = sum(r.ok and r.skipped for r in results)
    lines.append("")
    lines.append(
        f"{len(results) - bad - skipped}/{len(results)} checks passed"
        + ("" if not skipped else f", {skipped} SKIPPED")
        + ("" if not bad else f", {bad} FAILED")
    )
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ the click-through (TASK-078)
def until(p: Any, expr: str, what: str, timeout: float = LOAD_S) -> Any:
    """Wait for a JS expression to turn truthy (htmx swaps, SSE), then fail with what was being waited for."""
    return wait_for(lambda: p.js(expr), timeout, what, every=0.15)


CLICK_BUDGET_S = 180.0  # the whole click-through (TASK-078 asked for < 90 s; this is the hard stop)
_deadline: list[float | None] = [None]  # monotonic time after which no further step starts


def step(
    p: Any, name: str, fn: Callable[[], str | None], out: Path | None, shoot: bool = True
) -> Check:
    """Run one interaction. Any exception or console/CSP/HTTP problem during it is a FAIL row; a screenshot is taken either
    way unless `shoot` is False (a step that shows a secret must not leave a picture of it)."""
    res = Check(f"click:{name}", "desktop")
    p.problems.clear()
    limit = _deadline[0]
    try:
        if limit is not None and time.monotonic() > limit:
            raise QaDeadline("overall click-through budget used up: step not run")
        res.note = fn() or ""
    except QaSkip as e:
        res.skipped, res.note = True, str(e)
    except Exception as e:  # noqa: BLE001 - one broken step must not hide the rest
        res.problems.append(f"{type(e).__name__}: {e}"[:300])
    res.problems += list(dict.fromkeys(p.problems))
    if out is not None and shoot:
        with contextlib.suppress(Exception):
            p.shot(out / f"click-{name}.png")
    return res


def there(p: Any, selector: str) -> bool:
    return bool(p.js(f"!!document.querySelector({json.dumps(selector)})"))


def text_of(p: Any, selector: str) -> str:
    return str(p.js(f"(document.querySelector({json.dumps(selector)})||{{}}).innerText || ''"))


def appear(p: Any, selector: str, what: str) -> None:
    until(p, f"!!document.querySelector({json.dumps(selector)})", what)


def work_steps(p: Any, base: str, out: Path | None, n: str) -> list[Check]:
    """The Work page's loose tasks (TASK-189): open tasks by default, the finished ones behind their own toggle."""

    def loose_open_then_done() -> str:
        p.goto(base + "/dashboard/work", 0.6)
        appear(p, q("loose-view-list"), "the view switch")
        if (
            p.js(f"document.querySelector({json.dumps(q('loose'))}).getAttribute('data-view')")
            != "board"
        ):
            raise QaError("Pipeline is not the default view")
        p.click(q("loose-view-list"))
        appear(p, q("loose-task"), "loose tasks")
        if "Write the runbook" in text_of(p, q("loose")):
            raise QaError("a completed task is shown before the finished ones are opened")
        p.click(q("loose-done-toggle"))
        until(
            p,
            f"document.querySelector({json.dumps(q('loose'))}).innerText.includes('Write the runbook')",
            "finished tasks",
        )
        return "Pipeline by default; in List, open tasks and a Done toggle for the finished ones"

    return [step(p, "work-loose-tasks", loose_open_then_done, out)]


def channel_steps(p: Any, base: str, out: Path | None, n: str) -> list[Check]:
    marker = f"click-through post {n}"

    def post() -> str:
        p.goto(base + "/dashboard/channels", 0.6)
        p.click(q("room-fold", "system"))  # the room is filed under the closed System fold
        p.click(q("room-link", "room-general"))
        until(p, "location.pathname === '/dashboard/channels/room-general'", "the room to open")
        appear(p, q("feed"), "the room's feed")
        until(p, f"!!document.querySelector({json.dumps(q('feed-state'))}) && "
              f"!document.querySelector({json.dumps(q('feed-state'))}).textContent.includes('connecting')", "the live feed")  # fmt: skip
        state = text_of(p, q("feed-state")).strip()
        p.type_text(q("post-body"), "@cc-mini-dev " + marker)
        p.click(q("post-send"))
        until(
            p,
            f"document.querySelector({json.dumps(q('feed'))}).innerText.includes({json.dumps(marker)})",
            "the post in the feed",
        )
        appear(p, f"{q('post-ok')}, {q('post-err')}", "the post result")
        if there(p, q("post-err")):
            raise QaError("post failed: " + text_of(p, q("post-err"))[:100])
        return f"posted with a mention; appeared in the feed (feed state: {state})"

    return [step(p, "channels-post-mention", post, out)]


def agent_details(p: Any, agent: str) -> None:
    """Press an agent's Details. Its machine group is closed until opened (AGENTS-FOLD), and stays as this browser left it."""
    appear(p, q("agent-details", agent), "the agent card")
    group = p.js(
        "(() => {"
        f" const b = document.querySelector({json.dumps(q('agent-details', agent))});"
        f" const d = b && b.closest({json.dumps(q('device'))});"
        " return d && !d.open ? d.getAttribute('data-qa-id') : null; })()"
    )
    if group:
        p.click(q("device-head", group))
    p.click(q("agent-details", agent))


GROUPS_OPEN_JS = "[...document.querySelectorAll(%s)].filter(d => d.open).map(d => d.getAttribute('data-qa-id')).join()"
REFRESH_AGENTS_JS = "htmx.ajax('GET', '/dashboard/fragments/agent-cards', {target: '#agent-groups', swap: 'outerHTML'})"


def fold_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """AGENTS-FOLD: the machine groups arrive closed, open on a press, and stay open through a refresh and a reload."""

    def run() -> str:
        opened = GROUPS_OPEN_JS % json.dumps(q("device"))
        p.goto(base + "/dashboard/agents", 0.6)
        appear(p, q("device-head", "Mac Mini"), "the machine groups")
        p.js("localStorage.clear()")
        p.goto(base + "/dashboard/agents", 0.6)
        appear(p, q("device-head", "Mac Mini"), "the machine groups")
        if p.js(opened):
            raise QaError("a group is open before anyone pressed it")
        p.click(q("device-head", "Mac Mini"))
        until(p, f"{opened} === 'Mac Mini'", "the group to open")
        p.js(f"document.querySelector({json.dumps(q('agent-groups'))}).dataset.old = '1'")
        p.js(REFRESH_AGENTS_JS)
        until(
            p,
            f"!document.querySelector({json.dumps(q('agent-groups'))}).dataset.old",
            "the refresh",
        )
        until(p, f"{opened} === 'Mac Mini'", "the group to stay open after a refresh")
        p.goto(base + "/dashboard/agents", 0.6)
        until(p, f"{opened} === 'Mac Mini'", "the group to be open after a reload")
        p.click(q("device-head", "Mac Mini"))
        until(p, f"{opened} === ''", "the group to close")
        return "closed by default; opened, kept over a refresh and a reload, closed again"

    def phone() -> str:
        p.size(390, 844, True)
        try:
            run()
        finally:
            p.size(1440, 900, False)
        return "the same on a phone"

    return [step(p, "agents-fold", run, out), step(p, "agents-fold-phone", phone, out)]


def agent_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    tok: dict[str, str] = {}
    agent = "cc-mini-dev"

    def open_drawer() -> None:
        p.goto(base + "/dashboard/agents", 0.6)
        agent_details(p, agent)
        appear(p, q("agent-actions"), "the agent drawer")

    def rotate() -> str:
        open_drawer()
        p.click(q("agent-rotate"))
        appear(p, q("agent-confirm"), "the rotate confirm")
        p.click(q("agent-confirm-yes"))
        appear(p, q("new-token"), "the new token")
        t = text_of(p, q("new-token")).strip()
        if len(t) < 20:
            raise QaError("the shown token looks too short")
        tok["t"] = t
        return "token shown once (dev hub only; not in the report and no screenshot of this step)"

    def gone() -> None:
        open_drawer()
        if there(p, q("new-token")):
            raise QaError("a token element is on the page after reload")
        if tok.get("t") and tok["t"] in str(p.js("document.documentElement.outerHTML")):
            raise QaError("the token is still in the page after reload")

    rows = [
        step(p, "agents-rotate-token", rotate, out, shoot=False)
    ]  # the new token is on screen: no screenshot
    rows.append(step(p, "agents-token-gone-on-reload", gone, out))
    return rows


def security_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    def toggle() -> str:
        p.goto(base + "/dashboard/security", 0.6)
        if not there(p, q("toggle-off")):
            if not there(p, q("toggles")):
                raise QaError("no switches section at all")
            raise QaSkip(
                "the dev hub has no Slack ring/bridge, so there is no switch to flip: the off/cancel/confirm/on path is NOT tested here"
            )
        p.click(q("toggle-off"))
        appear(p, q("toggle-confirm"), "the switch-off confirm")
        p.click(q("toggle-cancel"))
        until(
            p, f"!document.querySelector({json.dumps(q('toggle-confirm'))})", "the confirm to close"
        )
        if there(p, q("toggle-on")):
            raise QaError("cancel switched it off")
        p.click(q("toggle-off"))
        appear(p, q("toggle-confirm"), "the switch-off confirm (2nd)")
        p.click(q("toggle-confirm-yes"))
        appear(p, q("toggle-on"), "it to switch off")
        p.click(q("toggle-on"))
        until(p, f"!document.querySelector({json.dumps(q('toggle-on'))})", "it to switch on again")
        return "off -> cancel (still on) -> confirm (off) -> on"

    return [step(p, "security-toggle", toggle, out)]


def team_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """TEAM-CONTROLS on a throwaway team: the delete sheet (never confirmed), then Stop's pending state."""
    page = base + "/dashboard/agents/teams/qa-team"

    def delete_sheet() -> str:
        p.goto(page, 0.8)
        p.click(q("team-delete"))
        appear(p, q("team-remove-typed"), "the delete sheet")
        shut = f"document.querySelector({json.dumps(q('team-remove-go'))}).disabled"
        if not p.js(shut):
            raise QaError("delete is enabled before the name is typed")
        p.type_text(q("team-remove-typed"), "QA tea")
        if not p.js(shut):
            raise QaError("delete is enabled by a partial name")
        p.type_text(q("team-remove-typed"), "m")
        until(p, f"!({shut})", "the button to open once the name is typed")
        return "closed until the exact name is typed; not confirmed"

    def stop_pending() -> str:
        p.goto(page, 0.8)
        p.click(q("team-stop", "qa-team"))
        appear(p, q("team-pending"), "the pending state")
        p.goto(page, 0.8)
        appear(p, q("team-pending"), "the pending state after a reload")
        return text_of(p, q("team-pending"))

    return [
        step(p, "team-delete-sheet", delete_sheet, out),
        step(p, "team-stop-pending", stop_pending, out),
    ]


def rules_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """R3: real clicks on the Rules screens (htmx under the console's CSP)."""
    agent = "cc-mini-dev"

    def pick_rule(key: str) -> None:
        """Open the composer, search the catalog and take the option; the value control then loads."""
        p.click(q("rules-add") + " > summary")
        appear(p, q("rule-search"), "the add-rule search")
        p.type_text(q("rule-search"), key.split("_")[0])
        appear(p, q("rule-option", key), "the rule among the options")
        p.click(q("rule-option", key))

    def add_rule() -> str:
        p.goto(base + f"/dashboard/rules?item=default&layer=agent:{agent}", 0.6)
        if (
            p.js(f"document.querySelector({json.dumps(q('rule-applies'))}).value")
            != f"agent:{agent}"
        ):
            raise QaError("the add form does not start at the layer the address names")
        pick_rule("report_max_lines")
        until(
            p,
            f"(document.querySelector({json.dumps(q('rules-add') + ' ' + q('rule-value'))})||{{}}).type === 'number'",
            "the number control",
        )
        p.click(q("rule-add"))
        appear(p, q("rules-confirm"), "the affects-N confirm")
        reach = text_of(p, q("rules-reach"))
        p.click(q("rules-confirm-yes"))
        appear(p, q("rule", "report_max_lines"), "the new rule")
        shown = p.js("location.search")
        if "item=default" not in shown or "agent" not in shown:
            raise QaError(f"the address lost the view after saving: {shown!r}")
        return f"{reach}; still on {shown}"

    def where() -> str:
        return str(p.js("location.pathname + location.search"))

    def title() -> str:
        return text_of(p, q("rules-title"))

    def list_and_address() -> str:
        """The left list opens each item in the pane; the address keeps it over a reload and Back."""
        p.goto(base + "/dashboard/rules", 0.6)
        appear(p, q("rules-nav"), "the list")
        first = title()
        p.click(q("preset", "overnight-build"))
        until(
            p,
            f"document.querySelector({json.dumps(q('rules-title'))})?.textContent.includes('Overnight')",
            "the preset's pane",
        )
        if "item=overnight-build" not in where():
            raise QaError(f"the address does not name the preset: {where()}")
        p.goto(base + where(), 0.6)  # a reload
        if "Overnight" not in title():
            raise QaError("a reload lost the item")
        for more in ("violations", "exceptions", "always"):
            p.click(q("rules-more", more))
            until(p, f"location.search.includes('item={more}')", f"the {more} pane")
        p.js("history.back()")
        until(p, "location.search.includes('item=exceptions')", "Back to the item before")
        p.click(q("rules-more", "violations"))
        appear(p, q("violation-group"), "a group of violations")
        p.click(q("violation-group") + " > summary")
        until(
            p,
            f"[...document.querySelectorAll({json.dumps(q('violation-group') + ' .r-viol')})].some(e => e.offsetParent)",
            "the entries of a group",
        )
        return f"{first} -> Overnight build -> violations (a group opens to its entries); reload and Back keep the item"

    def preset_pane() -> str:
        p.goto(base + "/dashboard/rules?item=overnight-build", 0.6)
        for sel, what in (
            (q("rules-duplicate"), "Duplicate"),
            (q("rules-when"), "When it runs"),
            (q("rules-switch"), "the switch"),
            (q("rules-table"), "the rules table"),
        ):
            appear(p, sel, what)
        return "title, Duplicate, table, When it runs and the switch are there"

    def duplicate() -> str:
        p.goto(base + "/dashboard/rules?item=overnight-build", 0.6)
        p.click(q("rules-duplicate"))
        until(
            p,
            f"document.querySelector({json.dumps(q('rules-title'))})?.textContent.includes('copy')",
            "the copy to open",
        )
        if "overnight-build-copy" not in where():
            raise QaError(f"the address did not follow the copy: {where()}")
        return f"{title()} opened; the address follows"

    def phone_list() -> str:
        p.size(390, 844, True)
        try:
            p.goto(base + "/dashboard/rules", 0.6)
            appear(p, q("rules-jump"), "the select that stands for the list")
            if p.js(f"!!document.querySelector({json.dumps(q('rules-nav'))}).offsetParent"):
                raise QaError("the list is still drawn beside the pane on a phone")
            if p.js("document.documentElement.scrollWidth > window.innerWidth"):
                raise QaError("the page scrolls sideways at phone width")
            high = p.js(
                f"Math.round(document.querySelector({json.dumps(q('rules-jump'))} + ' select').getBoundingClientRect().height)"
            )
            if high < 44:
                raise QaError(f"the select is {high}px to tap, 44 is the floor")
            p.js(
                f"(s => {{ s.value = 'overnight-build'; s.dispatchEvent(new Event('change', {{bubbles: true}})); }})"
                f"(document.querySelector({json.dumps(q('rules-jump') + ' select')}))"
            )
            until(
                p,
                "location.search.includes('item=overnight-build')",
                "the choice to open the preset",
            )
            rows = p.js(
                f"[...document.querySelectorAll({json.dumps(q('rules-table') + ' summary')})].map(e => Math.round(e.getBoundingClientRect().height))"
            )
            if rows and min(rows) < 44:
                raise QaError(f"a rule row is {min(rows)}px to tap, 44 is the floor")
            if p.js("document.documentElement.scrollWidth > window.innerWidth"):
                raise QaError("the preset pane scrolls sideways at phone width")
            return "the list is a select; the pane is full width; rows and select are 44px or more"
        finally:
            p.size(1440, 900, False)

    def team_leads_rule() -> str:
        p.goto(base + "/dashboard/rules?item=default", 0.6)
        pick_rule("compact_at_pct")
        p.select_option(q("rule-applies"), "Leads")
        until(
            p,
            f"(document.querySelector({json.dumps(q('rules-add') + ' ' + q('rule-value'))})||{{}}).type === 'number'",
            "the number control",
        )
        p.click(q("rule-add"))
        appear(p, q("rules-confirm"), "the affects-N confirm")
        reach = text_of(p, q("rules-reach"))
        p.click(q("rules-confirm-yes"))
        leads = (
            f"[...document.querySelectorAll({json.dumps(q('rule-applies-to'))})]"
            ".map(e => e.textContent.trim()).find(t => t.includes('Leads'))"
        )
        until(
            p, f"!!({leads})", "a rule row for the leads"
        )  # the old rows are there at once: wait for the new one
        row = p.js(leads)
        return f"{row}: {reach}"

    def drawer_overview() -> str:
        p.goto(base + "/dashboard/agents", 0.6)
        agent_details(p, agent)
        appear(p, q("drawer-tab-rules"), "the drawer")
        count = p.js("document.querySelectorAll('.agent-dr .dc').length")
        appear(p, q("drawer-roles"), "the Roles card")
        p.js(f"document.querySelector({json.dumps(q('drawer-roles'))}).scrollIntoView()")
        return f"{count} section cards; roles card shown"

    def drawer_tab() -> str:
        p.goto(base + "/dashboard/agents", 0.6)
        agent_details(p, agent)
        appear(p, q("drawer-tab-rules"), "the drawer tabs")
        p.click(q("drawer-tab-rules"))
        appear(p, q("rules-effective-row"), "the effective rules")
        count = p.js(f"document.querySelectorAll({json.dumps(q('rules-effective-row'))}).length")
        return f"{count} rules listed"

    def back_to_default() -> str:
        p.goto(base + "/dashboard/rules", 0.6)
        appear(p, q("mode-pill"), "the mode pill")
        p.click(q("rules-back-to-default"))
        appear(p, q("rules-confirm"), "the affects-N confirm")
        reach = text_of(p, q("rules-reach"))
        p.click(q("rules-confirm-yes"))
        until(p, f"!document.querySelector({json.dumps(q('mode-pill'))})", "the pill to go")
        return f"{reach}; pill gone"

    return [
        step(p, "rules-add-rule", add_rule, out),
        step(p, "rules-list-and-address", list_and_address, out),
        step(p, "rules-preset-pane", preset_pane, out),
        step(p, "rules-list-phone", phone_list, out),
        step(p, "rules-team-leads-rule", team_leads_rule, out),
        step(p, "agent-drawer", drawer_overview, out),
        step(p, "rules-agent-drawer-tab", drawer_tab, out),
        step(p, "rules-back-to-default", back_to_default, out),
        step(p, "rules-duplicate", duplicate, out),
    ]


def needs_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """NEEDS-YOU: open a row in place, press its button; then the same card at phone width."""

    def open_and_done() -> str:
        p.goto(base + "/dashboard", 1.2)
        appear(p, q("ny-row"), "the Needs-you rows")
        p.click(q("ny-open", "do"))
        until(
            p,
            f"!!(document.querySelector({json.dumps(q('ny-done'))})||{{}}).offsetParent",
            "the Do row to open",
        )
        if out is not None:
            p.shot(out / "needs-open.png")
        p.click(q("ny-done"))
        appear(p, q("ny-sent"), "the confirmation line")
        return text_of(p, q("ny-sent"))

    def phone() -> str:
        p.size(390, 844, True)
        try:
            p.goto(base + "/dashboard", 1.2)
            appear(p, q("ny-row"), "the Needs-you rows on a phone")
            p.click(q("ny-open", "answer"), "Phase 0")
            appear(p, q("ny-ask"), "one input per ask")
            if out is not None:
                p.shot(out / "needs-phone.png")
            if p.js("document.documentElement.scrollWidth > window.innerWidth"):
                raise QaError("the page scrolls sideways at phone width")
            return "one input per numbered ask; no sideways scroll"
        finally:
            p.size(1440, 900, False)

    def notice_done() -> str:
        p.goto(base + "/dashboard", 1.2)
        appear(p, q("ny-notes-open"), "the notices under the system line")
        p.click(q("ny-notes-open"))
        said = text_of(p, q("ny-notes-open"))
        if out is not None:
            p.shot(out / "needs-notices.png")
        p.click(q("ny-notice-done"))
        until(
            p,
            f"(document.querySelector({json.dumps(q('ny-notes-open'))})||{{}}).textContent !== {json.dumps(said)}",
            "one notice less",
        )
        return f"{said} -> {text_of(p, q('ny-notes-open'))}"

    def dismiss_all() -> str:
        p.goto(base + "/dashboard", 1.2)
        appear(p, q("ny-dismiss-all"), "Dismiss all on a section")
        count = "document.querySelectorAll('[data-qa=ny-row]').length"
        before = p.js(count)
        if out is not None:
            p.shot(out / "needs-before-dismiss-all.png")
        p.click(q("ny-dismiss-all"))
        until(p, f"{count} < {before}", "the section to go")
        return f"{before} rows -> {p.js(count)}"

    return [
        step(p, "needs-notice-done", notice_done, out),
        step(p, "needs-done", open_and_done, out),
        step(p, "needs-phone", phone, out, shoot=False),
        step(p, "needs-dismiss-all", dismiss_all, out),
    ]


TIPS_JS = "[...document.querySelectorAll('[role=\"tooltip\"]')].filter(t => t.checkVisibility()).map(t => t.id)"


def pill_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """HOME-LAYOUT-A: never two pill explanations at once (a clicked one used to stay under the hovered one)."""

    def one(what: str, key: str) -> None:
        until(p, f"{TIPS_JS}.join() === 'tip-{key}'", f"{what}: only the {key} explanation")

    def desktop() -> str:
        p.goto(base + "/dashboard", 0.6)
        appear(p, q("pill-i", "teams"), "the pills")
        p.click(q("pill-i", "teams"))
        one("after a click", "teams")
        pos = p.js(FIND_JS % (json.dumps(q("pill", "agents")), "null"))
        p.send("Input.dispatchMouseEvent", type="mouseMoved", x=pos[0], y=pos[1])
        one("hovering another pill", "agents")
        return "a clicked explanation gives way to the hovered one"

    def phone() -> str:
        p.size(390, 844, True)
        try:
            p.goto(base + "/dashboard", 0.6)
            appear(p, q("pill-i", "needs"), "the pills")
            p.click(q("pill-i", "needs"))
            one("(i) on the first pill", "needs")
            p.click(q("pill-i", "teams"))
            one("(i) on the second", "teams")
        finally:
            p.size(1440, 900, False)
        return "(i) on one pill, then another: only the second"

    return [step(p, "pill-one-tip", desktop, out), step(p, "pill-one-tip-phone", phone, out)]


# SEGMENTED-UI: every group of options in the console: (data-qa-id of the group, page, what to click first to show it).
SEG_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("needs-sort", "/dashboard", ""),
    ("presence", "/dashboard/agents", ""),
    ("agents-layout", "/dashboard/agents", ""),
    ("drawer-tabs", "/dashboard/agents", "agent"),
    ("model-lead", "/dashboard/agents", "wizard"),
    ("model-manager", "/dashboard/agents", "wizard"),
    ("model-engineer", "/dashboard/agents", "wizard"),
    ("pipeline", "/dashboard/work/teams/qa-team", ""),
    ("assign", "/dashboard/work/teams/qa-team", "directive"),
    ("directives", "/dashboard/work", ""),
    ("loose-view", "/dashboard/work", ""),
    ("loose-team", "/dashboard/work", ""),
    ("loose-status", "/dashboard/work", ""),
    ("brain-dim", "/dashboard/brain", "view"),
    ("brain-color", "/dashboard/brain", "view"),
    ("brain-tabs", "/dashboard/brain", ""),
)
# the options of one group: where each sits inside it, and how much room its words have at the sides
SEG_JS = """(sel => {
  const g = [...document.querySelectorAll(sel)].find(e => e.checkVisibility() && e.getClientRects().length);
  if (!g) return null;
  const opts = [...g.querySelectorAll(':scope > button:not(.bv-collapse), :scope > label > span')]
    .filter(e => e.checkVisibility() && e.getClientRects().length);
  g.scrollIntoView({block: 'center'});
  const box = g.getBoundingClientRect(), n = v => Math.round(v * 2) / 2;
  document.querySelectorAll('[data-qa-opt]').forEach(e => e.removeAttribute('data-qa-opt'));
  return {size: [n(box.width), n(box.height)], opts: opts.map((o, i) => {
    o.setAttribute('data-qa-opt', i);
    const r = o.getBoundingClientRect(), words = document.createRange(); words.selectNodeContents(o);
    const w = words.getBoundingClientRect();
    return {text: o.textContent.trim().slice(0, 24), rect: [n(r.left - box.left), n(r.top - box.top), n(r.width), n(r.height)],
            side: Math.min(w.left - r.left, r.right - w.right)};
  })};
})(%s)"""


def seg_group(p: Any, base: str, key: str, path: str, opener: str, phone: bool) -> str:
    """Click every option of one group: no option, and not the group, may change size or place."""
    sel = q("seg", key)
    p.goto(base + path, 0.3)
    if opener == "agent":
        agent_details(p, "cc-mini-dev")
    elif opener == "wizard":
        p.click(q("team-new"))
        until(p, f"!!document.querySelector({json.dumps(sel)})", "the wizard")
        p.js(
            "document.querySelectorAll('[data-pane]').forEach(e => e.hidden = e.getAttribute('data-pane') !== '3')"
        )
    elif opener == "directive":
        p.click(q("directive-new"))
    elif opener == "view" and phone:  # on a phone the choices of the graph stand behind one button
        p.click(q("brain-view"))
    read = SEG_JS % json.dumps(sel)
    until(p, f"({read} || {{opts: []}}).opts.length > 1", f"the {key} options")
    p.pump(0.25)
    first = p.js(read)
    rects = [o["rect"] for o in first["opts"]]
    heights = {r[3] for r in rects}
    if len(heights) != 1:
        raise QaError(f"{key}: options of different heights {sorted(heights)}")
    if phone and min(heights) < 44:
        raise QaError(f"{key}: {min(heights)}px to tap on a phone, 44 is the floor")
    if tight := [o["text"] for o in first["opts"] if o["side"] < 8]:
        raise QaError(f"{key}: no room beside the words of {tight}")
    for i in [
        *range(1, len(rects)),
        0,
    ]:  # the one chosen at the start goes last, so every click changes something
        p.js(read)
        p.click(f'{q("seg", key)} [data-qa-opt="{i}"]')
        p.pump(0.2)
        until(
            p,
            f"({read} || {{opts: []}}).opts.length === {len(rects)}",
            f"the {key} options after a click",
        )
        now = p.js(read)
        moved = [
            (a["text"], a["rect"], b["rect"])
            for a, b in zip(first["opts"], now["opts"], strict=True)
            if a["rect"] != b["rect"]
        ]
        if moved or now["size"] != first["size"]:
            raise QaError(
                f"{key}: clicking {first['opts'][i]['text']!r} moved {moved[:2]} group {first['size']} -> {now['size']}"
            )
        if (
            key == "brain-dim"
        ):  # a headless browser has no WebGL: the 3D view says so on the console, which is not this check's business
            p.problems[:] = [x for x in p.problems if "WebGL" not in x]
    return f"{len(rects)} options, none moved"


def layout_keeps_filter(p: Any, base: str) -> str:
    """SEGMENTED-UI: Cards/Table sits beside All/Online/Offline; choosing a layout leaves the filter and what it lists alone."""
    p.goto(base + "/dashboard/agents", 0.6)
    state = (
        f"(() => {{ const g = document.querySelector({json.dumps(q('seg', 'presence'))});"
        " return [g.querySelector('.on')?.getAttribute('data-f'),"
        " [...document.querySelectorAll('.agent-card')].filter(c => !c.hidden).length].join(' '); })()"
    )
    p.click(f'{q("seg", "presence")} [data-f="offline"]')
    p.pump(0.25)
    chosen = p.js(state)
    if not chosen.startswith("offline "):
        raise QaError(f"the Offline filter did not take: {chosen!r}")
    for layout in ("table", "cards"):
        p.click(f'{q("seg", "agents-layout")} [data-layout="{layout}"]')
        p.pump(0.25)
        if (now := p.js(state)) != chosen:
            raise QaError(
                f"choosing {layout} changed the filter or the list: {chosen!r} -> {now!r}"
            )
    return "the filter and its list survive both layouts"


def wizard_models_phone(p: Any, base: str) -> str:
    """MODEL-FABLE: wizard step 3 on a phone shows Fable, Opus, Sonnet, Haiku for the lead, none cut off or wrapped."""
    p.goto(base + "/dashboard/agents", 0.6)
    p.click(q("team-new"))
    sel = q("seg", "model-lead")
    until(p, f"!!document.querySelector({json.dumps(sel)})", "the wizard")
    p.js(
        "document.querySelectorAll('[data-pane]').forEach(e => e.hidden = e.getAttribute('data-pane') !== '3')"
    )
    p.pump(0.3)
    names = p.js(
        f"[...document.querySelectorAll({json.dumps(sel + ' button')})].map(b => b.textContent.trim()).join(',')"
    )
    if names != "Fable,Opus,Sonnet,Haiku":
        raise QaError(f"the model buttons read {names!r}, wanted Fable,Opus,Sonnet,Haiku")
    p.js(f"document.querySelector({json.dumps(sel)}).scrollIntoView({{block: 'center'}})")
    p.pump(0.2)
    return "Fable, Opus, Sonnet, Haiku in one row at 390 px"


def model_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """MODEL-FABLE: the picture of wizard step 3 on a phone. Not a new option group (the model groups are in SEG_GROUPS), so
    it is kept out of seg_steps, whose count test is 2 * (groups + 1)."""
    try:
        p.size(390, 844, True)
        return [step(p, "model-fable-wizard-phone", lambda: wizard_models_phone(p, base), out)]
    finally:
        p.size(1440, 900, False)


def seg_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """SEGMENTED-UI: every option group, desktop and phone: even heights, room at the sides, 44px to tap, nothing shifts."""
    results = []
    try:
        for size, w, h, mobile in SIZES:
            p.size(w, h, mobile)
            for key, path, opener in SEG_GROUPS:
                check = step(
                    p,
                    f"seg-{key}-{size}",
                    lambda k=key, u=path, o=opener, m=mobile: seg_group(p, base, k, u, o, m),
                    out,
                    shoot=False,
                )
                check.size = size
                results.append(check)
            check = step(
                p,
                f"seg-layout-keeps-filter-{size}",
                lambda: layout_keeps_filter(p, base),
                out,
                shoot=False,
            )
            check.size = size
            results.append(check)
    finally:
        p.size(1440, 900, False)
    return results


def machine_steps(p: Any, base: str, out: Path | None) -> list[Check]:
    """TEAMS-ANY-MACHINE: the wizard offers the MacBook (its supervisor reported, now asleep), and a team there reads Down."""

    def wizard() -> str:
        p.goto(base + "/dashboard/agents", 0.6)
        p.click(q("team-new"))
        appear(p, q("host-set"), "the host choice")
        said = text_of(p, q("host-set"))
        if "MacBook" not in said or "asleep or offline since" not in said:
            raise QaError(f"the wizard does not show the MacBook asleep: {said!r}")
        return said[:90]

    def down() -> str:
        p.goto(base + "/dashboard/agents/teams/mac-team", 0.8)
        appear(p, q("team-controls"), "the team controls")
        said = text_of(p, q("team-controls"))
        if "Down" not in said or "MacBook asleep or offline" not in said:
            raise QaError(f"the team does not read Down: {said!r}")
        return said[:90]

    return [step(p, "machine-wizard", wizard, out), step(p, "machine-down", down, out)]


def interact(
    p: Any, base: str, out: Path | None, n: str | None = None, budget_s: float = CLICK_BUDGET_S
) -> list[Check]:
    """Drive real clicks and typing through the four flows of TASK-078 (the tour has already logged in). No step STARTS
    after `budget_s` seconds; those rows fail with "budget used up" (a slow run cannot hang the caller for minutes)."""
    n = n or str(int(time.time()))[-5:]
    p.size(1440, 900, False)
    _deadline[0] = time.monotonic() + budget_s
    try:
        return [
            *needs_steps(p, base, out),
            *work_steps(p, base, out, n),
            *channel_steps(p, base, out, n),
            *fold_steps(p, base, out),
            *agent_steps(p, base, out),
            *security_steps(p, base, out),
            *pill_steps(p, base, out),
            *team_steps(p, base, out),
            *rules_steps(p, base, out),
            *machine_steps(p, base, out),
        ]
    finally:
        _deadline[0] = None


# ------------------------------------------------------------------------------------------------ orchestration
def _terminate(signum: int, _frame: Any) -> None:
    raise SystemExit(
        128 + signum
    )  # runs the finally below: the hub, the browser and the temp dir go away


def run(out: Path, browser: str, click: bool = True, theme: str | None = None) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="console-qa-")).resolve()
    hub = br = None
    page = None
    old = {}
    for sig in (signal.SIGTERM, signal.SIGHUP):  # SIGINT already raises KeyboardInterrupt
        with contextlib.suppress(
            ValueError
        ):  # not the main thread (tests): leave the handlers alone
            old[sig] = signal.signal(sig, _terminate)
    try:
        db = tmp / "hub.db"
        port, cdp = free_port(), free_port()
        if port == PROD_PORT:
            raise QaError("refusing: the free port is the production hub's")
        owner = hub_cli(tmp, db, "init")
        tokens = {
            a: hub_cli(
                tmp,
                db,
                "agent",
                "create",
                a,
                "--kind",
                k,
                "--tier",
                t,
                *(["--machine", m] if m else []),
            )
            for a, k, t, m in AGENTS
        }
        hub = start_hub(tmp, db, port)
        base = f"http://127.0.0.1:{port}"
        wait_for(
            lambda: urllib.request.urlopen(base + "/healthz", timeout=2).status == 200,
            40,
            "the dev hub",
        )  # noqa: S310
        seed(base, db, owner, tokens)
        br = start_browser(browser, tmp, cdp)
        wait_for(
            lambda: (
                urllib.request.urlopen(f"http://127.0.0.1:{cdp}/json/version", timeout=2).status
                == 200
            ),
            30,
            "the browser",
        )  # noqa: S310
        page = Page(cdp)
        page.origin = base
        if theme:
            page.send(
                "Emulation.setEmulatedMedia",
                features=[{"name": "prefers-color-scheme", "value": theme}],
            )
        out.mkdir(parents=True, exist_ok=True)
        results = tour(page, base, owner, out)
        if click:
            # first, while the seeded cards are all still there (the flows after it dismiss them), and outside their time budget
            results += seg_steps(page, base, out)
            results += model_steps(page, base, out)
            results += interact(page, base, out)
    except QaError as e:
        print(f"setup error: {e}", file=sys.stderr)
        return 2
    finally:
        if page is not None:
            page.close()
        stop(br)
        stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)  # hub.db, the browser profile, logs
        for sig, handler in old.items():
            signal.signal(sig, handler)
    text = render(results)
    print(text)
    (out / "report.txt").write_text(text + "\n")
    print(f"screenshots + report: {out}")
    return 0 if all(r.ok for r in results) else 1


def default_out(sd: str | None, when: datetime) -> Path:
    stamp = f"qa-{when:%Y%m%d-%H%M%S}"
    return (
        Path(sd) / "demo" / "console" / stamp
        if sd
        else Path(tempfile.gettempdir()) / f"console-{stamp}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument(
        "--out",
        type=Path,
        help="where screenshots and report.txt go (default $SD/demo/console/qa-<time>/)",
    )
    ap.add_argument(
        "--browser",
        help="path to a Chromium-family browser (default: Edge, Chrome, Chromium, $CONSOLE_QA_BROWSER)",
    )
    ap.add_argument(
        "--no-click", action="store_true", help="page tour only (skip the click-through)"
    )
    ap.add_argument(
        "--theme",
        choices=("light", "dark"),
        help="force the colour scheme (default: the browser's)",
    )
    a = ap.parse_args(argv)
    try:
        import websockets.sync.client  # noqa: F401
    except ImportError:
        print("SKIP: the `websockets` package is not installed (uv sync)")
        return 0
    exe = find_browser(a.browser)
    if exe is None:
        print(
            "SKIP: no Chromium-family browser found (Edge, Chrome or Chromium; or set CONSOLE_QA_BROWSER)"
        )
        return 0
    return run(
        a.out or default_out(os.environ.get("SD"), datetime.now()), exe, not a.no_click, a.theme
    )


if __name__ == "__main__":
    sys.exit(main())

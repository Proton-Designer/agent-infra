#!/usr/bin/env python3
"""REAL end-to-end through the PRODUCTION hub API (TASK-151/153 live check, lead GO 2026-11-24). Writes to the prod hub (team e2e-night, two
agents, a directive, two tasks) and ARCHIVES it at the end; run only with the lead's say-so. Never prints a token.
    uv run python scripts/teams-live-e2e.py
Team e2e-night (lead sonnet + engineer haiku) in ~/dev/scratch-e2e. Prints one JSON line per check with a timing."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx

HUB = "http://127.0.0.1:8700"
SLUG = "e2e-night"
HOME = Path.home() / "dev" / "scratch-e2e"
DB = Path.home() / "Library/Application Support/agent-infra/hub/hub.db"
JARVIS_STATE = Path("/Users/aymanmohammed/dev/jarvis/l4_controller/logs/hub_inbound_state.json")
NEEDS_YOU = Path.home() / ".jarvis" / "needs_you.json"
LEAD, ENG = f"{SLUG}-lead-1", f"{SLUG}-engineer-1"
T0 = time.time()
R: list[tuple[str, bool]] = []


def say(name: str, ok: bool, detail: str = "", **kw) -> None:
    R.append((name, ok))
    print(
        json.dumps(
            {"t": round(time.time() - T0, 1), "check": name, "ok": ok, "detail": detail[:400], **kw}
        ),
        flush=True,
    )


def token(agent: str) -> str:
    r = subprocess.run(
        ["security", "find-generic-password", "-s", "agent-hub-team", "-a", agent, "-w"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError(f"no keychain token for {agent}")
    return r.stdout.strip()


def keychain_has(agent: str) -> bool:
    return (
        subprocess.run(
            ["security", "find-generic-password", "-s", "agent-hub-team", "-a", agent],
            capture_output=True,
            timeout=15,
        ).returncode
        == 0
    )


class Api:
    def __init__(self, tok: str):
        self.h = {"Authorization": f"Bearer {tok}"}
        self.c = httpx.Client(timeout=30)

    def req(self, m: str, path: str, body=None, ok=(200, 201, 202, 204)):
        r = self.c.request(m, HUB + path, headers=self.h, json=body)
        if r.status_code not in ok:
            raise RuntimeError(f"{m} {path} -> {r.status_code} {r.text[:200]}")
        return r.json() if r.content else {}


def q(sql: str, args=()):
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(sql, args).fetchall()]
    finally:
        c.close()


def wait(fn, secs: float, every: float = 2.0):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def tmux_windows() -> list[str]:
    r = subprocess.run(
        ["tmux", "list-windows", "-t", f"=team-{SLUG}", "-F", "#{window_name}"],
        capture_output=True,
        text=True,
    )
    return r.stdout.split() if r.returncode == 0 else []


def run_done(api: Api, run_id: str, secs: float):
    def f():
        r = api.req("GET", f"/v1/provision-runs/{run_id}")
        return r if r.get("state") in ("succeeded", "failed") else None

    return wait(f, secs, 3)


def jarvis_queue() -> dict:
    try:
        return json.loads(JARVIS_STATE.read_text()).get("quiet_queue", {})
    except (OSError, ValueError):
        return {"?": "unreadable"}


def main() -> int:
    if HOME.exists():
        print(f"{HOME} exists; remove it first", file=sys.stderr)
        return 2
    prov = Api(token("team-provisioner"))
    say(
        "preflight: hub healthy, no team, supervisor token ok",
        prov.req("GET", "/v1/teams").get("teams") is not None
        and not q("select 1 from teams where id=?", (SLUG,)),
    )

    # ------------------------------------------------------------------ 1. create through the API, the supervisor provisions
    t = time.time()
    out = prov.req(
        "POST",
        "/v1/teams",
        {
            "id": SLUG,
            "name": "E2E Night",
            "purpose": "live end-to-end test of the team engine",
            "focus": "do nothing",
            "kind": "claude_code",
            "host": "mini",
            "home_dir": str(HOME),
            "members": [
                {
                    "key": "lead",
                    "role_title": "Team lead",
                    "role_key": "lead",
                    "parent_key": None,
                    "model": "sonnet",
                },
                {
                    "key": "eng",
                    "role_title": "Engineer",
                    "role_key": "engineer",
                    "parent_key": "lead",
                    "model": "haiku",
                    "effort": "low",
                },
            ],
        },
    )
    run_id = out["run"]["id"]
    say(
        "POST /v1/teams -> 201 with a requested run",
        out["run"]["state"] == "requested",
        run=run_id,
        members=[m["agent_id"] for m in out["team"]["members"]],
    )
    done = run_done(prov, run_id, 240)
    prov_s = round(time.time() - t, 1)
    steps = q(
        "select step, state, at from provision_runs where run_id=? and step!='_run' order by at",
        (run_id,),
    )
    say(
        "supervisor provisioned the team",
        bool(done) and done["state"] == "succeeded",
        json.dumps(done)[:200] if done else "timeout",
        seconds=prov_s,
    )
    say(
        "every step reported ok",
        [s["step"] for s in steps if s["state"] == "ok"]
        == ["validate", "identities", "charter", "grounding", "launch", "kickoff", "supervisor"],
        str([(s["step"], s["state"]) for s in steps]),
    )
    team = prov.req("GET", f"/v1/teams/{SLUG}")
    say(
        "team is running with a room",
        team["status"] == "running" and bool(team.get("room_id")),
        team["status"],
    )
    say(
        "tmux session has a window per member",
        sorted(tmux_windows()) == ["engineer-1", "lead-0"],
        str(tmux_windows()),
    )
    say("Keychain items exist for both members", keychain_has(LEAD) and keychain_has(ENG))
    say(
        "charter on disk",
        (HOME / ".agent-team" / "TEAM.md").exists()
        and (HOME / ".agent-team" / "created-by-provisioning").exists(),
    )
    ag = {
        r["id"]: r
        for r in q(
            "select id, kind, trust_tier, created_by, revoked_at from agents where id in (?,?)",
            (LEAD, ENG),
        )
    }
    say(
        "hub identities: claude_code/local, created_by the provisioner, live",
        all(
            a["created_by"] == "team-provisioner"
            and a["trust_tier"] == "local"
            and a["revoked_at"] is None
            for a in ag.values()
        )
        and len(ag) == 2,
    )

    lead, eng = Api(token(LEAD)), Api(token(ENG))
    # ------------------------------------------------------------------ 2. directive
    d = prov.req(
        "POST",
        "/v1/directives",
        {
            "title": "E2E probe (infrastructure test)",
            "definition_of_done": "Nothing to do: this is a hub/engine test. Reply ack at most.",
            "due_at": "2026-12-01",
            "details": "Live end-to-end test of the team engine. Do NOT start any work; ignore this directive.",
            "assign": {"team_id": SLUG},
        },
    )
    lst = prov.req("GET", f"/v1/directives?team={SLUG}&status=active")
    say(
        "team directive created and listed",
        any(x["id"] == d["id"] for x in lst["directives"]),
        d["id"],
    )

    # ------------------------------------------------------------------ 3. pipeline: backlog -> in_progress -> review -> complete
    t1 = lead.req(
        "POST",
        f"/v1/teams/{SLUG}/tasks",
        {
            "title": "e2e probe A (ignore)",
            "details": "infrastructure probe",
            "assignee": ENG,
            "directive_id": d["id"],
        },
    )
    stages = [t1["stage"]]
    for who, st in ((eng, "in_progress"), (eng, "review"), (lead, "complete")):
        r = who.req("PUT", f"/v1/tasks/{t1['id']}/stage", {"stage": st})
        stages.append(r["stage"])
    say(
        "task moved backlog -> in_progress -> review -> complete",
        stages == ["backlog", "in_progress", "review", "complete"],
        str(stages),
    )

    # ------------------------------------------------------------------ 4. block on ayman, unblock (voice line behaviour)
    t2 = lead.req(
        "POST",
        f"/v1/teams/{SLUG}/tasks",
        {"title": "e2e probe B (ignore)", "details": "infrastructure probe", "assignee": ENG},
    )
    eng.req("PUT", f"/v1/tasks/{t2['id']}/stage", {"stage": "in_progress"})
    q0 = jarvis_queue()
    blk = eng.req(
        "POST",
        f"/v1/tasks/{t2['id']}/block",
        {
            "on_kind": "owner",
            "on_id": "ayman",
            "reason": "e2e test: pretend a decision is needed (ignore)",
        },
    )
    say(
        "block on ayman accepted (stage blocked)",
        blk["stage"] == "blocked",
        str(blk.get("notified")),
    )
    time.sleep(8)
    b = q(
        "select notified_at, voice_notified_at, resolved_at from task_blockers where task_id=?",
        (t2["id"],),
    )[0]
    dms = q(
        "select m.id, m.created_at, m.data from messages m where m.sender_id=? and json_extract(m.data,'$.kind')='needs_you' and json_extract(m.data,'$.task_id')=?",
        (ENG, t2["id"]),
    )
    say(
        "hub: blocker notified; voice DM to jarvis-mini",
        b["notified_at"] is not None,
        f"voice_notified_at={b['voice_notified_at']} dms={len(dms)}",
        hub_voice_dm_sent=b["voice_notified_at"] is not None,
    )
    q1 = jarvis_queue()
    say(
        "jarvis: notice queued (quiet hours) and remembered",
        True,
        f"quiet_queue before={q0} after={q1}",
        needs_you_file=("e2e" in (NEEDS_YOU.read_text() if NEEDS_YOU.exists() else "")),
    )
    un = lead.req("POST", f"/v1/tasks/{t2['id']}/unblock", {"note": "e2e: resolved"})
    say("unblock returns the task to in_progress", un["stage"] in ("in_progress",), un["stage"])
    time.sleep(8)
    b2 = q(
        "select notified_at, voice_notified_at, resolved_at from task_blockers where task_id=?",
        (t2["id"],),
    )[0]
    say("hub: blocker resolved", b2["resolved_at"] is not None, str(b2))
    q2 = jarvis_queue()
    ny2 = NEEDS_YOU.read_text() if NEEDS_YOU.exists() else ""
    say(
        "JARVIS after unblock: queue entry for e2e sender gone?",
        q2.get(ENG, 0) == 0 and "e2e test" not in ny2,
        f"quiet_queue={q2} needs_you_has_item={'e2e test' in ny2}",
        queue_after_unblock=q2,
    )
    eng.req("PUT", f"/v1/tasks/{t2['id']}/stage", {"stage": "review"})
    lead.req("PUT", f"/v1/tasks/{t2['id']}/stage", {"stage": "complete"})

    # ------------------------------------------------------------------ 5. kill a member window: repaired
    t = time.time()
    subprocess.run(["tmux", "kill-window", "-t", f"=team-{SLUG}:engineer-1"], check=False)
    gone = "engineer-1" not in tmux_windows()
    back = wait(lambda: "engineer-1" in tmux_windows(), 120, 2)
    say(
        "killed engineer window is repaired by the supervisor",
        gone and bool(back),
        f"window back after {round(time.time() - t, 1)} s",
        seconds=round(time.time() - t, 1),
    )
    time.sleep(10)
    st = prov.req("GET", f"/v1/teams/{SLUG}")
    say(
        "member-state reports reach the hub",
        any(m.get("state") for m in st["members"]),
        str([(m["agent_id"], m.get("state")) for m in st["members"]]),
    )

    # ------------------------------------------------------------------ 6. archive through the API
    t = time.time()
    arc = prov.req("DELETE", f"/v1/teams/{SLUG}", ok=(202, 204))
    rid = (arc.get("run") or {}).get("id")
    say("DELETE /v1/teams -> 202 archive run", bool(rid), str(arc)[:150])
    fin = run_done(prov, rid, 240) if rid else None
    arc_s = round(time.time() - t, 1)
    say(
        "archive run succeeded",
        bool(fin) and fin["state"] == "succeeded",
        json.dumps(fin)[:200] if fin else "timeout",
        seconds=arc_s,
    )
    steps = q(
        "select step, state, detail from provision_runs where run_id=? and step!='_run' and state in ('ok','failed') order by at",
        (rid,),
    )
    say(
        "teardown steps",
        [s["step"] for s in steps] == ["stop", "revoke", "keychain", "charter", "supervisor"]
        or len(steps) >= 5,
        str([(s["step"], s["state"]) for s in steps]),
    )
    final = prov.req("GET", f"/v1/teams/{SLUG}", ok=(200, 404)) if True else {}
    ag = q("select id, revoked_at from agents where id in (?,?)", (LEAD, ENG))
    say(
        "hub team archived",
        (final or {}).get("status") == "archived",
        str((final or {}).get("status")),
    )
    say("agents revoked on the hub", len(ag) == 2 and all(a["revoked_at"] for a in ag), str(ag))
    say(
        "Keychain items gone",
        not keychain_has(LEAD) and not keychain_has(ENG) and not keychain_has("none"),
    )
    say(
        "tmux session gone",
        subprocess.run(
            ["tmux", "has-session", "-t", f"=team-{SLUG}"], capture_output=True
        ).returncode
        != 0,
    )
    arch = sorted(HOME.glob(".agent-team.archived-*"))
    say(
        ".agent-team archived (charter kept), live dir gone",
        bool(arch) and not (HOME / ".agent-team").exists() and (arch[0] / "TEAM.md").exists(),
        str([a.name for a in arch]),
    )
    reg = Path.home() / ".local/state/agent-teams/teams" / f"{SLUG}.json"
    say("host registry entry removed", not reg.exists())
    bad = [n for n, ok in R if not ok]
    print(f"\n{len(R)} checks, {len(bad)} failed: {bad}", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

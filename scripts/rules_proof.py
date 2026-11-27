"""Live proof of RULES.md "Done when" 2-4 on the throwaway staging hub (scripts/rules-proof.sh; never production).

2  a mode with a schedule a few minutes ahead opens and closes on time, its agent gets ONE notice, /v1/rules/me changes, the
   console pill shows it; the plugin hook injects the rules block at startup and after a compaction; a denied Agent call is
   blocked and recorded
3  a commit naming a card moves it to review (the real git hooks and the real CLI), the deploy step's command completes it, a
   stale card in progress gets one reminder
4  a team with no_subagents still denies Agent, another team does not (also read for the real teams in the copy)

The report holds check names, ids, hashes and times: never message text."""

# a sequential proof script: its steps run one at a time, so blocking subprocess and file calls are fine
# ruff: noqa: ASYNC221, ASYNC240

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from staging_smoke import (
    LEAD_SCOPES,
    Ctx,
    n,
    record,
    rows,
    set_team_running,
    setup,
    why,
    write_report,
)

TZ = ZoneInfo("America/Chicago")
MODE = n("proof-mode")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HOOK = "integrations/claude-code/plugin/scripts/hub_hook.py"
BLOCK = "Owner's standing rules for you"
LAST_KNOWN = "(rules: last known, hub unreachable)"
LOCKED_HEAD = "Locked rules for every session on this machine:"


async def until(check: Any, seconds: float, every: float = 3.0) -> Any:
    end = time.monotonic() + seconds
    while True:
        got = await check()
        if got or time.monotonic() > end:
            return got
        await asyncio.sleep(every)


async def team(c: Ctx, name: str, policies: dict[str, Any], home: str) -> dict[str, str]:
    """A scratch team (lead + engineer) with tokens, marked running as its supervisor would."""
    ids = {"id": name, "lead": f"{name}-lead-1", "eng": f"{name}-engineer-1"}
    c.make(ids["lead"], LEAD_SCOPES)
    c.make(ids["eng"])
    members = [
        {"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"},
        {
            "key": "e1",
            "role_title": "Engineer",
            "role_key": "engineer",
            "model": "sonnet",
            "parent_key": "lead",
        },
    ]
    r = await c.call("ayman", "POST", "/v1/teams", json={"id": name, "name": name, "color": "violet", "host": "mini",
                     "home_dir": home, "members": members, "policies": policies})  # fmt: skip
    if r.status_code != 201:
        raise RuntimeError(f"team {name}: {r.status_code} {r.text[:150]}")
    await c.call("ayman", "POST", f"/v1/teams/{name}/room/sync")
    set_team_running(c.a.scratch, name)
    return ids


async def me(c: Ctx, who: str, etag: str = "") -> httpx.Response:
    headers = {"Authorization": f"Bearer {c.tok[who]}"}
    if etag:
        headers["If-None-Match"] = f'"{etag}"'
    return await c.http.get("/v1/rules/me", headers=headers)


def keys(body: dict[str, Any]) -> dict[str, Any]:
    return {r["key"]: r["value"] for r in body.get("rules", [])}


def notices(c: Ctx, agent: str) -> int:
    return rows(
        c.a.scratch,
        "SELECT count(DISTINCT m.id) FROM messages m JOIN members x ON x.room_id=m.room_id AND x.agent_id=?"
        " WHERE m.sender_id='system' AND m.data LIKE '%rules_changed%'",
        (agent,),
    )[0][0]


# ------------------------------------------------------------------------------------------------ the schedule
class Window:
    def __init__(self) -> None:
        now = datetime.now(TZ)
        self.start = now.replace(second=0, microsecond=0) + timedelta(
            minutes=3
        )  # at least 2 minutes ahead
        self.end = self.start + timedelta(minutes=2)

    def body(self, target: str, ruleset: str) -> dict[str, Any]:
        return {"ruleset": ruleset, "target": target, "days": [DAYS[self.start.weekday()]],
                "start": self.start.strftime("%H:%M"), "end": self.end.strftime("%H:%M"), "enabled": True}  # fmt: skip


async def schedule_prepare(c: Ctx, ids: dict[str, str]) -> dict[str, Any]:
    r = await c.call("ayman", "POST", "/v1/rules/rulesets", json={"name": MODE})
    if r.status_code != 201:
        raise RuntimeError(f"mode: {r.status_code} {r.text[:150]}")
    mode = r.json()["id"]
    r = await c.call("ayman", "POST", f"/v1/rules/rulesets/{mode}/rules",
                     json={"scope_kind": "all", "rule_key": "report_max_lines", "value": 3})  # fmt: skip
    if r.status_code != 201:
        raise RuntimeError(f"mode rule: {r.status_code} {r.text[:150]}")
    first = (
        await me(c, ids["eng"])
    ).json()  # the agent has read its rules: it can be told of a change
    window = Window()
    r = await c.call(
        "ayman", "POST", "/v1/rules/schedules", json=window.body(f"team:{ids['id']}", mode)
    )
    record("2 schedule saved, opening in 2-3 minutes", r.status_code == 201,
           f"{window.start:%H:%M}-{window.end:%H:%M} Central, target team:{ids['id']}" if r.status_code == 201 else r.text)  # fmt: skip
    now_on = (await c.call("ayman", "GET", "/v1/rules/activations")).json()["activations"]
    record("2 nothing active before the window", not [a for a in now_on if a["ruleset"] == mode],
           f"hash {first['hash'][:8]}, notices {notices(c, ids['eng'])}")  # fmt: skip
    console = httpx.AsyncClient(base_url=c.a.hub, timeout=20)
    login = await console.post("/dashboard/login", data={"token": c.tok["ayman"]})
    pill = await console.get("/dashboard/fragments/rules-pill")
    record(
        "2 pill hidden before the window",
        login.status_code == 303 and MODE not in pill.text,
        pill.status_code,
    )
    return {"mode": mode, "window": window, "before": first["hash"], "console": console}


async def schedule_verify(c: Ctx, ids: dict[str, str], s: dict[str, Any]) -> None:
    window, mode, eng = s["window"], s["mode"], ids["eng"]

    async def active() -> list[dict[str, Any]]:
        got = (await c.call("ayman", "GET", "/v1/rules/activations")).json()["activations"]
        return [a for a in got if a["ruleset"] == mode]

    wait = (window.start - datetime.now(TZ)).total_seconds()
    got = await until(active, max(wait, 0) + 90)
    late = (datetime.now(TZ) - window.start).total_seconds()
    record("2 the schedule activates the mode", bool(got) and got[0]["source"] == "schedule",
           f"started {got[0]['started_at']} until {got[0]['until']}" if got else f"nothing {late:.0f}s after start")  # fmt: skip
    if not got:
        return

    async def told() -> bool:
        return notices(c, eng) >= 1

    await until(told, 100)
    body = (await me(c, eng)).json()  # not before the notice: a read clears the need for one
    record("2 /v1/rules/me changes", body["hash"] != s["before"] and keys(body).get("report_max_lines") == 3,
           f"{s['before'][:8]} -> {body['hash'][:8]}, report_max_lines={keys(body).get('report_max_lines')}")  # fmt: skip
    r = await me(c, eng, body["hash"])
    record("2 unchanged rules answer 304 to If-None-Match", r.status_code == 304, r.status_code)
    pill = (await s["console"].get("/dashboard/fragments/rules-pill")).text
    record(
        "2 the console pill shows the mode", MODE in pill and "until" in pill, "mode-pill" in pill
    )
    await asyncio.sleep(65)  # one more minute tick
    record(
        "2 exactly ONE rules-changed notice for the activation",
        notices(c, eng) == 1,
        f"notices {notices(c, eng)}",
    )

    async def gone() -> bool:
        return not await active()

    wait = (window.end - datetime.now(TZ)).total_seconds()
    ended = await until(gone, max(wait, 0) + 90)
    late = (datetime.now(TZ) - window.end).total_seconds()
    record(
        "2 the mode ends on time",
        ended and late < 75,
        f"seen ended {late:.0f}s after {window.end:%H:%M}",
    )

    async def again() -> bool:
        return notices(c, eng) >= 2

    await until(again, 100)
    after = (await me(c, eng)).json()
    record("2 after the window the old rules are back, told once", after["hash"] == s["before"] and notices(c, eng) == 2,
           f"hash {after['hash'][:8]}, notices {notices(c, eng)}")  # fmt: skip
    pill = (await s["console"].get("/dashboard/fragments/rules-pill")).text
    record("2 pill hidden again", MODE not in pill, "")
    await s["console"].aclose()


# ------------------------------------------------------------------------------------------------ the plugin hook
def hook(c: Ctx, event: str, data: dict[str, Any], extra: dict[str, str]) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": c.a.scratch, "HUB_URL": c.a.hub, "HUB_MACHINE": "staging",
           "HUB_SESSION_DIR": f"{c.a.scratch}/hook-state", **extra}  # fmt: skip
    done = subprocess.run([sys.executable, str(Path(c.a.repo, HOOK)), event], input=json.dumps(data), env=env,
                          capture_output=True, text=True, timeout=60, cwd=c.a.scratch, check=False)  # fmt: skip
    if done.returncode:
        raise RuntimeError(f"hook {event} exit {done.returncode}: {done.stderr[-150:]}")
    return done.stdout


def context(out: str) -> str:
    try:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]
    except (ValueError, KeyError, TypeError):
        return out


async def hook_session_start(c: Ctx) -> None:
    launcher = n("launcher")
    # a launcher holds what it hands to the sessions it spawns
    c.make(
        launcher,
        "agents:spawn,hub:read,hub:send,hub:rooms,hub:tasks,brain:read,brain:read_content",
        kind="sdk_worker",
    )
    env = {
        "HUB_TEST_MODE": "1",
        "HUB_TEST_LAUNCHER_TOKEN": c.tok[launcher],
        "HUB_CLAUDE_PID": "424242",
    }
    sid = n("session")
    for source in ("startup", "compact"):
        text = context(
            hook(c, "session-start", {"session_id": sid, "source": source, "cwd": c.a.scratch}, env)
        )
        block = text[text.find(BLOCK) :] if BLOCK in text else ""
        record(f"2 hook session-start ({source}) injects the rules block", bool(block),
               f"{block.count(chr(10) + '- ')} rules, {block[len(BLOCK) : len(BLOCK) + 24].strip()}" if block else "no block")  # fmt: skip


# ------------------------------------------------------------------------------------------------ when session-start cannot get in
DEAD_HUB = "http://127.0.0.1:9"  # nothing listens: the hub is down for this call


def has_block(c: Ctx, sid: str, source: str, env: dict[str, str]) -> bool:
    return BLOCK in context(
        hook(c, "session-start", {"session_id": sid, "source": source, "cwd": c.a.scratch}, env)
    )


async def hook_when_it_cannot_get_in(c: Ctx) -> None:
    """Runs after `hook_session_start` and the deny checks: this machine has a session cache and a locked rule on record.
    Every call passes test tokens, so no Keychain is read."""
    good = {
        "HUB_TEST_MODE": "1",
        "HUB_TEST_LAUNCHER_TOKEN": c.tok[n("launcher")],
        "HUB_CLAUDE_PID": "424242",
    }
    got = has_block(c, n("session"), "compact", {**good, "HUB_URL": DEAD_HUB})
    record(
        "2b hub down at a compaction: the session's cached rules block is injected",
        got,
        "block" if got else "no block",
    )

    weak = n("weak-launcher")
    c.make(weak, "agents:spawn", kind="sdk_worker")  # a spawn with it is refused (403)
    sid = n("refused")
    env = {"HUB_TEST_MODE": "1", "HUB_TEST_LAUNCHER_TOKEN": c.tok[weak], "HUB_CLAUDE_PID": "454545"}
    text = context(
        hook(c, "session-start", {"session_id": sid, "source": "startup", "cwd": c.a.scratch}, env)
    )
    # no identity, so no answer of its own: only the locks that cover ANY session (commit_identity is locked for all). The team's
    # locked no_subagents must NOT reach it: a plain session on this machine is nobody's team member.
    labelled = LAST_KNOWN in text and LOCKED_HEAD in text
    everyone = "Commit as the owner" in text
    team_only = "Never start subagents" in text
    record("2b a NEW session whose spawn is refused (403) is given the machine-wide locked rules only",
           labelled and everyone and not team_only,
           f"commit_identity={everyone} team no_subagents={team_only}" if labelled else "no labelled block")  # fmt: skip
    data = {
        "session_id": sid,
        "tool_name": "Agent",
        "tool_input": {"prompt": "x"},
        "cwd": c.a.scratch,
    }
    out = hook(c, "rules-gate", data, env)
    record(
        "2b that session with no identity is not held to a team's lock (Agent allowed)",
        not out.strip(),
        "allowed" if not out.strip() else "deny",
    )

    fixed = n("fixed")
    c.make(fixed)
    env = {"HUB_TEST_MODE": "1", "HUB_TEST_FIXED_TOKEN": c.tok[fixed], "HUB_FIXED_AGENT": fixed,
           "HUB_FIXED_TOKEN_ITEM": f"agent-hub-{fixed}", "HUB_CLAUDE_PID": "464646"}  # fmt: skip
    sid = n("fixed-session")
    first = has_block(c, sid, "startup", env)
    record(
        "2b a fixed identity (lead, librarian) gets the block when the hub is up",
        first,
        "block" if first else "no block",
    )
    got = has_block(c, sid, "compact", {**env, "HUB_URL": DEAD_HUB})
    record("2b a fixed identity compacting while the hub is down keeps its rules block", got,
           "block" if got else "no block, although this session has them cached")  # fmt: skip


# ------------------------------------------------------------------------------------------------ deny
def gate(c: Ctx, agent: str, sid: str) -> str:
    env = {"AGENT_TEAM_AGENT": agent, "HUB_TOKEN": c.tok[agent], "HUB_CLAUDE_PID": "434343"}
    hook(c, "rules-start", {"session_id": sid, "source": "startup", "cwd": c.a.scratch}, env)
    data = {
        "session_id": sid,
        "tool_name": "Agent",
        "tool_input": {"prompt": "x"},
        "cwd": c.a.scratch,
    }
    out = hook(c, "rules-gate", data, env)
    if not out.strip():
        return "allowed"
    return json.loads(out)["hookSpecificOutput"]["permissionDecision"]


async def deny_and_teams(c: Ctx, strict: dict[str, str], open_team: dict[str, str]) -> None:
    a, b = strict["eng"], open_team["eng"]
    got = gate(c, a, n("gate-a"))
    record("2 an Agent call is denied in the no_subagents team", got == "deny", f"{a}: {got}")
    # a member's NEW session while the hub is down: nothing of its own yet, so the member's last copy (it is known who it is)
    env = {
        "AGENT_TEAM_AGENT": a,
        "HUB_TOKEN": c.tok[a],
        "HUB_CLAUDE_PID": "434344",
        "HUB_URL": DEAD_HUB,
    }
    data = {
        "session_id": n("gate-down"),
        "tool_name": "Agent",
        "tool_input": {"prompt": "x"},
        "cwd": c.a.scratch,
    }
    out = hook(c, "rules-gate", data, env)
    denied = (
        bool(out.strip()) and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    )
    record(
        "2b a member with a new session and the hub down is still denied Agent",
        denied,
        "deny" if denied else "allowed",
    )
    seen = (await c.call("ayman", "GET", f"/v1/rules/violations?agent={a}")).json()["violations"]
    hit = [v for v in seen if v["rule_key"] == "no_subagents" and v["source"] == "hook"]
    record(
        "2 the denial is a violation row",
        bool(hit),
        f"{len(hit)} row(s) at {hit[0]['at']}" if hit else seen,
    )
    got = gate(c, b, n("gate-b"))
    record("4 another team is not denied", got == "allowed", f"{b}: {got}")
    for who, wanted in ((a, True), (b, None)):
        found = keys((await me(c, who)).json()).get("no_subagents")
        record(
            f"4 resolved no_subagents for {'the strict' if wanted else 'the other'} team",
            found is wanted,
            found,
        )

    real = rows(
        c.a.scratch,
        "SELECT m.team_id, m.agent_id, t.policies FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.removed_at IS NULL AND t.status!='archived' AND t.id NOT LIKE 'smk%' ORDER BY m.team_id, m.agent_id",
    )
    forbidding = {t for t, _, p in real if json.loads(p or "{}").get("no_subagents") is True} | {
        "agent-hub"
    }
    strict_real = [(t, who) for t, who, _ in real if t in forbidding]
    in_strict = {who for _, who in strict_real}
    other_real = [(t, who) for t, who, _ in real if t not in forbidding and who not in in_strict]
    for label, group, wanted in (("forbidding", strict_real, True), ("other", other_real, False)):
        answers = {}
        for _, who in group:
            r = await c.call("ayman", "GET", f"/v1/rules/preview?agent={who}")
            if r.status_code == 200:
                answers[who] = keys(r.json()).get("no_subagents") is True
        wrong = sorted(who for who, v in answers.items() if v is not wanted)
        record(f"4 real teams in the copy, {label}: unchanged behaviour", None if not answers else not wrong,
               f"{len(answers)} members, teams {sorted({t for t, _ in group})}" + (f"; differ: {wrong}" if wrong else ""))  # fmt: skip


# ------------------------------------------------------------------------------------------------ pipeline
def fake_deploy(c: Ctx) -> Path:
    """A stand-in for the deployed checkout: its `prod.sh hub ...` is the STAGING hub's CLI."""
    folder = Path(c.a.scratch, "fake-deploy")
    (folder / "scripts").mkdir(parents=True, exist_ok=True)
    quoted = " ".join("'" + x.replace("'", "'\\''") + "'" for x in c.a.hubenv)
    script = folder / "scripts" / "prod.sh"
    script.write_text(
        f"#!/bin/sh\nshift\ncd '{c.a.scratch}' && exec {quoted} '{sys.executable}' -m hub \"$@\"\n"
    )
    script.chmod(0o755)
    return folder


def git(c: Ctx, repo: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": c.a.scratch, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "AGENT_INFRA_DEPLOY": str(Path(c.a.scratch, "fake-deploy"))}  # fmt: skip
    done = subprocess.run(["git", "-C", str(repo), "-c", "user.name=proof", "-c", "user.email=proof@invalid", *args],
                          env=env, capture_output=True, text=True, timeout=90, check=False)  # fmt: skip
    if done.returncode:
        raise RuntimeError(f"git {args[0]}: {done.stderr[-200:]}")
    return done.stdout + done.stderr


def state_of(c: Ctx, task: str) -> str:
    return rows(c.a.scratch, "SELECT state FROM tasks WHERE message_id=?", (task,))[0][0]


async def card(c: Ctx, ids: dict[str, str], title: str) -> str:
    r = await c.call(ids["lead"], "POST", f"/v1/teams/{ids['id']}/tasks",
                     json={"title": title, "details": "", "assignee": ids["eng"]})  # fmt: skip
    if r.status_code != 201:
        raise RuntimeError(f"card: {r.status_code} {r.text[:150]}")
    task = r.json().get("id") or r.json()["task"]["id"]
    await c.call(ids["eng"], "PUT", f"/v1/tasks/{task}/stage", json={"stage": "in_progress"})
    return task


async def pipeline(c: Ctx, ids: dict[str, str], repo: Path) -> None:
    fake_deploy(c)
    git(c, repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(c, repo, "add", "a.txt")
    git(c, repo, "commit", "-q", "-m", "start")
    done = subprocess.run(["bash", str(Path(c.a.repo, "scripts/install-git-hooks.sh")), str(repo)],
                          capture_output=True, text=True, timeout=60, check=False,
                          env={"PATH": os.environ["PATH"], "HOME": c.a.scratch})  # fmt: skip
    record("3 git hooks install into a repository", done.returncode == 0, done.stdout)

    first, second = (
        await card(c, ids, "TASK-901 proof card, committed on main"),
        await card(c, ids, "TASK-902 proof card, merged"),
    )
    record(
        "3 two cards in progress",
        state_of(c, first) == state_of(c, second) == "working",
        f"{first} {second}",
    )
    (repo / "a.txt").write_text("b\n")
    git(c, repo, "commit", "-q", "-m", "TASK-901 proof change", "--", "a.txt")
    record(
        "3 a commit on main naming a card moves it to review",
        state_of(c, first) == "review",
        f"{first}: {state_of(c, first)}",
    )

    git(c, repo, "checkout", "-q", "-b", "TASK-902-proof")
    (repo / "b.txt").write_text("b\n")
    git(c, repo, "add", "b.txt")
    git(c, repo, "commit", "-q", "-m", "TASK-902 work on a branch")
    record(
        "3 a commit on a branch moves nothing",
        state_of(c, second) == "working",
        state_of(c, second),
    )
    git(c, repo, "checkout", "-q", "main")
    before = git(c, repo, "rev-parse", "HEAD").strip()
    git(c, repo, "merge", "-q", "--no-ff", "-m", "Merge TASK-902-proof", "TASK-902-proof")
    after = git(c, repo, "rev-parse", "HEAD").strip()
    record(
        "3 merging the branch moves its card to review",
        state_of(c, second) == "review",
        f"{second}: {state_of(c, second)}",
    )

    line = "hub pipeline-refs deployed --repo"
    record("3 prod.sh deploy runs the deployed step", line in Path(c.a.repo, "scripts/prod.sh").read_text(),
           "static: a real deploy is not run in staging")  # fmt: skip
    run = [str(Path(c.a.scratch, "fake-deploy/scripts/prod.sh")), "hub", "pipeline-refs", "deployed",
           "--repo", str(repo), "--range", f"{before}..{after}"]  # fmt: skip
    out = subprocess.run(run, capture_output=True, text=True, timeout=90, check=False)
    record("3 the deploy step completes the deployed card", state_of(c, second) == "completed" and state_of(c, first) == "review",
           f"{second}: {state_of(c, second)}; not in the range {first}: {state_of(c, first)}")  # fmt: skip
    again = subprocess.run(run, capture_output=True, text=True, timeout=90, check=False)
    record(
        "3 running it again moves nothing",
        out.returncode == again.returncode == 0 and "0 card(s) moved" in again.stdout,
        again.stdout,
    )


async def stale_prepare(c: Ctx, ids: dict[str, str]) -> str:
    task = await card(c, ids, "TASK-903 proof card that goes quiet")
    old = (
        (datetime.now(ZoneInfo("UTC")) - timedelta(hours=3))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    db = sqlite3.connect(Path(c.a.scratch, "hub.db"), timeout=10)
    try:
        with db:
            db.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (old, task))
    finally:
        db.close()
    return task


def nudges(c: Ctx, task: str) -> int:
    return rows(c.a.scratch, "SELECT count(*) FROM messages WHERE sender_id='system' AND data LIKE ? AND data LIKE ?",
                ("%pipeline_stale%", f"%{task}%"))[0][0]  # fmt: skip


async def stale_verify(c: Ctx, ids: dict[str, str], task: str) -> None:
    async def sent() -> int:
        return nudges(c, task)

    got = await until(sent, 130)
    await asyncio.sleep(65)  # another sweep must not repeat it
    seen = (await c.call("ayman", "GET", f"/v1/rules/violations?agent={ids['eng']}")).json()[
        "violations"
    ]
    mine = [v for v in seen if v["rule_key"] == "pipeline_hygiene" and task in v["detail"]]
    record("3 a stale card in progress gets exactly one reminder and one violation", got == 1 and nudges(c, task) == 1 and len(mine) == 1,
           f"{task}: reminders {nudges(c, task)}, violations {len(mine)}")  # fmt: skip


async def run(a: argparse.Namespace) -> None:
    c = Ctx(a)
    try:
        await setup(c)
        repo = Path(a.scratch, "proof-repo")
        repo.mkdir()
        strict = await team(c, n("strict"), {"no_subagents": True}, f"{a.scratch}/strict-home")
        other = await team(c, n("open"), {}, str(repo.resolve()))
        sched = await schedule_prepare(c, other)
        stale = await stale_prepare(c, other)
        for name, step in (
            ("hook_session_start", lambda: hook_session_start(c)),
            ("deny_and_teams", lambda: deny_and_teams(c, strict, other)),
            ("hook_when_it_cannot_get_in", lambda: hook_when_it_cannot_get_in(c)),
            ("pipeline", lambda: pipeline(c, other, repo.resolve())),
            ("stale_card", lambda: stale_verify(c, other, stale)),
            ("schedule", lambda: schedule_verify(c, other, sched)),
        ):
            try:
                await step()
            except Exception as e:  # noqa: BLE001  one scenario failing must not hide the others
                record(f"scenario {name} ran", False, why(e))
    except Exception as e:  # noqa: BLE001
        record("setup", False, why(e))
    finally:
        await c.http.aclose()


def main() -> int:
    argv = sys.argv[1:]
    cut = argv.index("--")
    p = argparse.ArgumentParser()
    for name in ("--repo", "--scratch", "--hub", "--brain", "--brain-writes", "--source", "--out"):
        p.add_argument(name, default="")
    a = p.parse_args(argv[:cut])
    a.hubenv = argv[cut + 1 :]
    asyncio.run(run(a))
    code = write_report(a)
    report = Path(a.out)
    report.write_text(
        report.read_text()
        .replace("# Staging smoke test", "# Rules proof (staging)")
        .replace(", every new flag on", "")
    )
    return code


if __name__ == "__main__":
    sys.exit(main())

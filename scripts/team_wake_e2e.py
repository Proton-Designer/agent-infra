#!/usr/bin/env python3
"""TEAM-WAKE-FROM-START, LIVE: a brand-new team hears its first messages with nobody typing. Writes to the production hub: creates a
throwaway 2-member team (lead sonnet + engineer haiku, ~/dev/scratch-wake-e2e-<time>), DMs both, requires each to have a registered
wake and to READ the DM within DEADLINE_S, no `pane_changed` skip, then archives the team and removes the folder.
COST: two real Claude sessions for about two minutes per run. Run on the hub's Mac:  uv run python scripts/team_wake_e2e.py
Prints one line per check; exit 0 only when all pass. Never prints a token."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

HUB = "http://127.0.0.1:8700"
DEADLINE_S = 30.0
DB = Path.home() / "Library/Application Support/agent-infra/hub/hub.db"
SUP_LOG = Path.home() / "Library/Logs/agent-infra/team-supervisor.log"


def q(sql: str, args: tuple[Any, ...] = ()) -> list[Any]:
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def main() -> int:
    stamp = time.strftime("%m%d%H%M%S")
    slug, home = f"wake-e2e-{stamp}", Path.home() / "dev" / f"scratch-wake-e2e-{stamp}"
    tok = subprocess.run(
        [
            "security",
            "find-generic-password",
            "-s",
            "agent-hub-team",
            "-a",
            "team-provisioner",
            "-w",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()
    if not tok:
        print("not set up: no Keychain token for team-provisioner", file=sys.stderr)
        return 2
    api = httpx.Client(base_url=HUB, timeout=30, headers={"Authorization": f"Bearer {tok}"})
    bad: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print("PASS" if ok else "FAIL", name, detail, flush=True)
        if not ok:
            bad.append(name)

    def call(method: str, path: str, body: Any = None) -> dict[str, Any]:
        r = api.request(method, path, json=body)
        if r.status_code >= 300:
            raise RuntimeError(f"{method} {path} -> {r.status_code} {r.text[:200]}")
        return r.json() if r.content else {}

    def run_wait(run_id: str) -> str:
        end = time.time() + 300
        while time.time() < end:
            state = call("GET", f"/v1/provision-runs/{run_id}").get("state")
            if state in ("succeeded", "failed"):
                return str(state)
            time.sleep(2)
        return "timeout"

    member = {"model": "sonnet", "effort": "low"}
    out = call(
        "POST",
        "/v1/teams",
        {
            "id": slug,
            "name": f"Wake E2E {stamp}",
            "purpose": "throwaway wake test, do nothing",
            "focus": "do nothing",
            "kind": "claude_code",
            "host": "mini",
            "home_dir": str(home),
            "members": [
                {**member, "key": "lead", "role_title": "Team lead", "role_key": "lead", "parent_key": None},
                {**member, "key": "eng", "role_title": "Engineer", "role_key": "engineer",
                 "parent_key": "lead", "model": "haiku"},
            ],
        },
    )  # fmt: skip
    ids = [m["agent_id"] for m in out["team"]["members"]]
    try:
        state = run_wait(out["run"]["id"])
        check("provisioned", state == "succeeded", state)
        sent = {
            a: call("POST", f"/v1/dm/{a}/messages", {"body": "Wake test: reply ok."}) for a in ids
        }
        started = time.time()
        waiting = dict(sent)
        while waiting and time.time() - started < DEADLINE_S:
            for a, msg in list(waiting.items()):
                read = q(
                    "SELECT 1 FROM members mem JOIN messages m ON m.room_id=mem.room_id"
                    " WHERE mem.agent_id=? AND m.id=? AND mem.last_read_seq >= m.seq",
                    (a, msg["id"]),
                )
                if read:
                    check(f"{a} read its DM", True, f"{time.time() - started:.0f} s")
                    del waiting[a]
            time.sleep(1)
        for a in waiting:
            check(f"{a} read its DM", False, f"not within {DEADLINE_S:.0f} s")
        for a in ids:
            wake = q("SELECT wake FROM agents WHERE id=?", (a,))[0][0]
            check(f"{a} has a wake", bool(wake) and '"tmux"' in wake)
        skips = [
            line
            for line in SUP_LOG.read_text(errors="replace").splitlines()[-5000:]
            if f'"{slug}"' in line and "skipped:pane_changed" in line
        ]
        check("no pane_changed skip", not skips, str(len(skips)))
    finally:
        arc = call("DELETE", f"/v1/teams/{slug}")
        rid = (arc.get("run") or {}).get("id") or arc.get("run_id")
        check("archived", bool(rid) and run_wait(str(rid)) == "succeeded")
        shutil.rmtree(home, ignore_errors=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

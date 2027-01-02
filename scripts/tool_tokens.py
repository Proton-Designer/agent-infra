#!/usr/bin/env python3
"""What the answer of each hub tool costs an agent, in tokens: the real hub and the real MCP endpoint on an empty test hub that is
filled with made-up traffic (a team of 9 with 62 cards, 3 directives, 12 rooms, 24 unread messages).

    uv run python scripts/tool_tokens.py [--json out.json] [--against before.json] [--show team_info]

Two columns, because apps differ in what they hand their model: `data` is structuredContent (Claude Code), `text` the text half of the
same answer (apps that read only that). Tokens are characters / 4, an estimate that is the same before and after; ids cost more in
truth. No network, no live data, nothing is written outside a temporary folder."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if (
    __name__ == "__main__"
):  # as the live hub runs; read when hub.mcp is imported (tests/mcp/test_slim.py sets its own)
    os.environ["HUB_COMMS_FORMAT"] = "compact"

from hub.agents import service as agents
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.limits import Limits
from hub.messages import service as messages
from hub.rooms import service as rooms
from hub.teams import directives, pipeline, truth
from hub.teams import service as teams
from tests.mcp.conftest import Env, open_env

TEAM = "sample-team"
LEAD, ME = f"{TEAM}-lead-1", f"{TEAM}-engineer-1"
REVIEWER = f"{TEAM}-reviewer-1"
OWNER_SCOPES = ["admin", "hub:read", "hub:send", "hub:tasks", "hub:directives"]
ROLES = [("lead", "Team lead"), *[("engineer", "Engineer")] * 5, ("reviewer", "Reviewer"), ("custom", "Designer"), ("custom", "Writer")]  # fmt: skip
CARDS = (  # (where it ends, how many)
    ("backlog", 30), ("in_progress", 6), ("review", 4), ("blocked", 4), ("complete", 18),
)  # fmt: skip
LONG = (
    "The export now writes one file per month. Checked: 41 tests pass, and the page opens with an empty month too. "
    "Left open: the button text on a narrow screen. Please look at the two files named in the card, above all at the order of the "
    "writes, and say whether the second index is needed.\n"
)
# the tools an agent calls in a working day, with the arguments it gives
CALLS: list[tuple[str, str, dict[str, Any]]] = [
    (ME, "whoami", {}),
    (ME, "briefing", {}),
    (ME, "read_inbox", {"mark_read": False}),
    (ME, "get_history", {"room": "#sample-build"}),
    (ME, "send", {"room": "#sample-build", "text": "The second index is needed.", "mentions": [LEAD, REVIEWER]}),
    (ME, "list_pipeline", {"team": TEAM}),
    (ME, "team_info", {"team": TEAM}),
    (ME, "my_role", {}),
    (ME, "list_agents", {}),
    (ME, "list_rooms", {}),
    (ME, "list_teams", {}),
    (ME, "list_directives", {}),
]  # fmt: skip


async def fill(env: Env) -> None:
    db, state = env.app.state.db, env.app.state
    truth.ON = True  # reviews stand on the card (creating the app has read the flag)
    owner = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(OWNER_SCOPES), "t")
    await agents.create_permanent(
        db, None, id="ayman", kind="human", tier="owner", scopes=OWNER_SCOPES, allow_owner=True
    )
    seen: dict[str, int] = {}
    members, ids = [], []
    for i, (key, title) in enumerate(ROLES):
        seen[key] = seen.get(key, 0) + 1
        ids.append(f"{TEAM}-{key}-{seen[key]}")
        await env.agent(ids[-1])
        members.append({"key": f"m{i}", "role_title": title, "role_key": key,
                        "model": "opus" if i == 0 else "sonnet", **({"parent_key": "m0"} if i else {})})  # fmt: skip
    await teams.create_team(db, state, owner, {
        "id": TEAM, "name": "Sample team", "color": "violet", "host": "mini", "home_dir": "/srv/sample", "members": members,
        "purpose": "Keeps the monthly export, its page and its checks in order.",
    })  # fmt: skip
    await teams.room_sync(db, state, owner, TEAM)
    who = {
        a: AuthContext(a, "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "t")
        for a in ids
    }
    lead = who[LEAD]
    for n in range(3):
        await directives.create_directive(
            db, state, owner, title=f"Monthly export, part {n + 1}",
            definition_of_done="- every month has its own file\n- the page shows an empty month\n- the checks run on both machines\n- "
            "the runbook says how to run it again", assign={"team_id": TEAM})  # fmt: skip
    for n in range(10):
        room = await rooms.create_room(
            db,
            lead,
            f"sample-room-{n}",
            "group",
            "What the export needs",
            [ME, REVIEWER],
            Limits(),  # a fresh one each: no pace is kept while the hub is filled
        )
        assert room
    await rooms.create_room(db, lead, "sample-build", "group", "The build", ids[1:], Limits())
    n = 0
    for stage, many in CARDS:
        for _ in range(many):
            n += 1
            state.limits = Limits()
            card = await pipeline.add_task(
                db, state, lead, TEAM, f"Export step {n}: write the file of a month", LONG, assignee=ids[1 + n % 5])  # fmt: skip
            at = card["id"]
            if stage == "backlog":
                continue
            await pipeline.move_task(db, state, lead, at, "in_progress")
            if stage == "blocked":
                await pipeline.block_task(
                    db,
                    state,
                    who[ids[1 + n % 5]],
                    at,
                    "agent",
                    REVIEWER,
                    "waits for the look at the second index",
                )
            elif stage != "in_progress":
                await pipeline.move_task(db, state, lead, at, "review", reviewer=REVIEWER)
                if stage == "complete":
                    await pipeline.move_task(db, state, owner, at, "complete")
    async with db.write() as c:  # what was said while the hub was filled is not what is measured
        await c.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages)")
    for n in range(24):
        sender = who[ids[2 + n % 7]]
        text = (f"Step {n}: done.", f"Step {n}. {LONG}", f"Step {n}. {LONG * 5}")[n % 3]
        data = {"kind": "status", "card": n} if n % 6 == 1 else None
        if n % 8 == 7:
            await messages.send_dm(db, sender, ME, text, data=data, limits=Limits())
        else:
            await messages.send_message(
                db,
                sender,
                "#sample-build",
                text,
                data=data,
                mentions=[ME] if n % 4 == 0 else None,
                limits=Limits(),
            )


def tokens(text: str) -> int:
    return -(-len(text) // 4)


async def measure(show: str | None) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    with tempfile.TemporaryDirectory() as tmp:
        async with open_env(Path(tmp)) as env:
            await fill(env)
            for who, name, args in CALLS:
                async with env.session(who) as s:
                    res = await s.call_tool(name, args)
                text = "".join(getattr(b, "text", "") for b in res.content)
                if res.is_error:
                    raise SystemExit(f"{name}: {text}")
                data = json.dumps(res.structured_content, ensure_ascii=False, separators=(",", ":"))
                out[name] = {"data": tokens(data), "text": tokens(text)}
                if name == show:
                    print(text)
    return out


def table(now: dict[str, dict[str, int]], was: dict[str, dict[str, int]] | None) -> str:
    def cell(name: str, half: str) -> str:
        n = now[name][half]
        if was is None or name not in was:
            return f"{n:>8}"
        b = was[name][half]
        return f"{b:>6} -> {n:>5} {100 * (n - b) // max(b, 1):>+4}%"

    lines = [f"{'tool':16}{'data':>20}{'text':>22}"]
    for name in sorted(now, key=lambda x: -(was or now).get(x, now[x])["data"]):
        lines.append(f"{name:16}{cell(name, 'data'):>20}{cell(name, 'text'):>22}")
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--json", help="write the numbers to this file")
    p.add_argument("--against", help="an earlier --json file to compare with")
    p.add_argument("--show", help="also print the answer of this tool")
    a = p.parse_args()
    got = asyncio.run(measure(a.show))
    if a.json:
        Path(a.json).write_text(json.dumps(got, indent=1) + "\n")
    print(table(got, json.loads(Path(a.against).read_text()) if a.against else None))


if __name__ == "__main__":
    main()

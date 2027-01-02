"""PROOF OF TRACK 4 (knowledge and truth), one command, printed step by step:

    agent-job test -- .venv/bin/python -m pytest -q -s tests/brain/test_track4_proof.py -p no:cacheprovider

A made-up card is finished with a decision -> the librarian is given it and writes the line into its note -> another agent, who
never saw the first card, starts a related one and is shown that note.

REAL: the hub and its MCP tools (cards, handoff, new_decisions, decisions_done), brain-mcp over HTTP with real tokens and
rights, the member settings the launcher writes, and the hook script a member runs, as its own process.
STAND-INS (what this does not prove): the librarian's judgement (this file writes the line where a model would), Google Drive
and the graph (a note held in memory), and that a model shown the note goes on to read it."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import uvicorn

from brain.mcp.app import create_app as create_brain_app
from brain.mcp.auth import HubAuth
from brain.usage import UsageLog
from hub.agents.service import create_permanent
from hub.brain import decisions
from hub.delivery import handoffs
from hub_teams import launcher
from scripts import prove_track4_live
from tests.brain.mcp_fakes import FakeReader, FakeSource, N
from tests.hub_teams.test_brain_member import _spec
from tests.mcp.conftest import Env, open_env
from tests.teams.test_teams_mcp import call, setup

ROOT = Path(__file__).resolve().parents[2]
NOTE_ID = "1ProofNoteShedPaintDecisions01"
DECIDED = "The shed and the fence are painted moss green, never white"
FIRST, SECOND = "Choose the shed paint", "Paint the fence beside the shed"


class Words(FakeReader):
    """Any word of the query matches, as the full-text search does."""

    async def search(self, a, query, k, type_, tags, mode="hybrid"):
        words = query.casefold().split()
        return [
            {**self._ptr(n), "score": 1.0}
            for n in self._vis(a)
            if any(w in f"{n.title} {n.summary}".casefold() for w in words)
        ][:k]


def step(text: str) -> None:
    print(f"\n== {text}", flush=True)


async def ok(env: Env, who: str, tool: str, **args):
    out, err = await call(env, who, tool, **args)
    assert not err, f"{who} {tool}: {out}"
    return out


async def test_a_decision_made_on_one_card_is_shown_to_whoever_starts_the_next(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(handoffs, "ON", True)  # HUB_HANDOFFS, on where the hub runs
    monkeypatch.setenv("HUB_BRAIN_DECISIONS", "kg2")  # the tools are offered from the start
    monkeypatch.setattr(decisions, "TEAMS", ())  # put back afterwards
    async with open_env(tmp_path) as env:
        await setup(env)
        await proof(env)


async def proof(env: Env) -> None:
    work = Path(tempfile.mkdtemp(prefix="track4-"))
    db = env.app.state.db
    await decisions.since(db, decisions.datetime.now(decisions.UTC))  # switched on now
    await env.agent("librarian")

    step("1. a card is finished with a decision in its handoff")
    first = await ok(env, "kg2-lead-1", "add_pipeline_task", team="kg2", title=FIRST,
                     details="pick one", assignee="kg2-engineer-1")  # fmt: skip
    await ok(env, "kg2-engineer-1", "move_task", task_id=first["id"], stage="in_progress")
    await ok(env, "kg2-engineer-1", "write_handoff", task_id=first["id"], goal="pick the paint",
             decisions=[DECIDED])  # fmt: skip
    done = await ok(env, "kg2-engineer-1", "move_task", task_id=first["id"], stage="complete")
    print(f"card {first['id']} '{FIRST}' is {done['stage']}; decision: {DECIDED}")

    step("2. the librarian is given it, writes one dated line into the note, and says so")
    waiting = await ok(env, "librarian", "new_decisions")
    assert [c["card"] for c in waiting["cards"]] == [first["id"]], waiting
    line = f"- 2027-01-02: {waiting['cards'][0]['decisions'][0]} (decided in card {first['id']} by kg2)"
    note_file = work / "Shed paint - Decisions.md"
    note_file.write_text(f"# Shed paint - Decisions\n{line}\n")
    await ok(env, "librarian", "decisions_done", card=first["id"], outcome="added", note_id=NOTE_ID)
    assert (await ok(env, "librarian", "new_decisions"))["cards"] == []
    print(f"{note_file}:\n{note_file.read_text()}")

    step("3. brain-mcp serves that note's pointer to whoever may read")
    svc = await create_permanent(db, None, id="brain-svc", kind="sdk_worker", tier="local",
                                 scopes=["auth:introspect"])  # fmt: skip
    note = N(NOTE_ID, "Shed paint - Decisions", "business", summary=DECIDED)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://hub")
    usage = work / "brain-usage.db"
    brain = create_brain_app(Words([note]), FakeSource({NOTE_ID: note_file.read_text()}),
                             HubAuth(http, svc.token), usage_log=True, usage_db=str(usage))  # fmt: skip
    server = uvicorn.Server(uvicorn.Config(brain, host="127.0.0.1", port=0, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:  # noqa: ASYNC110  (uvicorn gives a flag, no event)
            await asyncio.sleep(0.05)
        url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"

        step("4. another agent, with the right to read, starts a related card")
        async with db.write() as c:
            row = await (
                await c.execute("SELECT scopes FROM agents WHERE id='kg2-engineer-2'")
            ).fetchone()
            scopes = sorted({*json.loads(row["scopes"]), "brain:read"})
            await c.execute(
                "UPDATE agents SET scopes=? WHERE id='kg2-engineer-2'", (json.dumps(scopes),)
            )
        second = await ok(env, "kg2-lead-1", "add_pipeline_task", team="kg2", title=SECOND,
                          details="two coats", assignee="kg2-engineer-2")  # fmt: skip
        moved = await ok(
            env, "kg2-engineer-2", "move_task", task_id=second["id"], stage="in_progress"
        )
        print(f"move_task answered: {json.dumps(moved)}")

        step("5. the hook a member runs after every hub call, as its own process")
        os.environ["BRAIN_CARD_NOTES"] = "1"
        try:
            spec = _spec(work, True)
            member = next(m for m in spec.members if m.brain)
            settings = launcher.render_settings(spec, member)
        finally:
            os.environ.pop("BRAIN_CARD_NOTES", None)
        assert settings["env"]["BRAIN_CARD_NOTES"] == "1"
        got = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, str(ROOT / "integrations/claude-code/plugin/scripts/hub_hook.py"), "member-evidence"],
            input=json.dumps({
                "hook_event_name": "PostToolUse", "tool_name": "mcp__hub__move_task",
                "session_id": "11111111-2222-3333-4444-555555555555",
                "tool_input": {"task_id": second["id"], "stage": "in_progress"},
                "tool_response": [{"type": "text", "text": json.dumps(moved)}],
            }),  # fmt: skip
            env={
                "PATH": os.environ["PATH"], "HOME": str(work), **settings["env"],
                "AGENT_TEAM_DIR": str(work), "HUB_SESSION_DIR": str(work / "sessions"),
                "HUB_TOKEN": env.tokens["kg2-engineer-2"], "HUB_URL": "http://127.0.0.1:9",
                "BRAIN_URL": url,
            },  # fmt: skip
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        assert got.returncode == 0, got.stderr
        shown = json.loads(got.stdout)["hookSpecificOutput"]["additionalContext"]
        print(f"the agent's context now holds:\n{shown}")
        assert "Shed paint - Decisions" in shown and NOTE_ID in shown and "moss green" in shown
    finally:
        server.should_exit = True
        await serving
        await http.aclose()

    seen = sqlite3.connect(usage).execute("SELECT agent, tool FROM calls").fetchall()
    assert ("kg2-engineer-2", "find_notes") in seen, seen
    step(f"PROVEN ON STAND-INS: brain-usage.db says {seen}")


def test_the_live_check_says_what_it_can_read_and_nothing_more(tmp_path):
    hub_db, usage = tmp_path / "hub.db", tmp_path / "usage.db"
    con = sqlite3.connect(hub_db)
    con.execute("CREATE TABLE brain_decisions(task_id TEXT, state TEXT, note_id TEXT, at TEXT)")
    con.commit()
    assert [p for _, p, _ in prove_track4_live.check(str(hub_db), "c1")] == [False]
    con.execute("INSERT INTO brain_decisions VALUES ('c1','added','n1','2027-01-02T10:00:00.000Z')")
    con.commit()
    con.close()
    log = UsageLog(str(usage))
    log.record("lead", "find_notes", {}, [])

    def passed() -> list[bool]:
        return [p for _, p, _ in prove_track4_live.check(str(hub_db), "c1", str(usage))]

    assert passed() == [True, True, False]  # shown, not opened
    log.record("lead", "read_note", {"drive_id": "n1"}, {})
    assert passed() == [True, True, True]

"""W2-9: wake latency per kind of agent, ladder off and on, on a THROWAWAY hub (a fresh database in a temp folder, a loopback
port, no production data, nothing can be rung anywhere). No model: the agents are scripts.

    .venv/bin/python scripts/wake_latency.py [--scale 20] [--messages 12] [--out report.md]

The four kinds (what makes a real agent read):
  push        holds a long poll (hub_channel / wait_for_message) and reads as soon as something arrives
  hook        reads at its next turn boundary (a hook peeks): a turn lasts 10-120 s
  doorbell    idle in a team pane: reads only when the team host types the doorbell the ladder asks for
  offline     never reads (with the ladder, it ends as a card on Ayman's Home)

Time is compressed: every agent delay and ladder timeout is divided by --scale and the results are multiplied back, so the table
is in real-world seconds. The hub's own processing (milliseconds) is multiplied too, which can only overstate a latency.
Measured: message created -> READ (the room cursor passed it), the same definition as the digest's read latency (TASK-234)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import random
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import uvicorn

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1])
)  # run directly: the repo is not on the path

from hub.agents import service  # noqa: E402
from hub.app import create_app  # noqa: E402
from hub.auth import scopes as sc  # noqa: E402
from hub.config import Settings  # noqa: E402
from hub.db.conn import Database  # noqa: E402
from hub.db.util import now  # noqa: E402
from hub.delivery import ladder  # noqa: E402
from hub.messages import stats  # noqa: E402

KINDS = ("push", "hook", "doorbell", "offline")
TURN_S = (10.0, 120.0)  # a hook-only agent's turn
HOST_S = 10.0  # how often the team host reports and collects doorbells
DOORBELL_TURN_S = 5.0  # from the typed line to the read
GAP_S = (30.0, 60.0)  # between two messages to the same agent
SWEEP_S = 5.0  # the ladder's own pace
WORK = ["hub:read", "hub:send"]


@dataclass
class Rig:
    client: httpx.AsyncClient
    db: Database
    tokens: dict[str, str]
    scale: float

    def head(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"}

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds / self.scale)

    async def read_all(self, who: str, wait: int = 0) -> int:
        """What an agent does when it looks: fetch, then move each room's cursor past what it got."""
        got = await self.client.get(
            "/v1/inbox", params={"wait": wait, "limit": 100}, headers=self.head(who)
        )
        got.raise_for_status()
        top: dict[str, int] = {}
        for m in got.json().get("messages", []):
            room = m["room"]["id"] if isinstance(m.get("room"), dict) else m["room"]
            top[room] = max(top.get(room, 0), m["seq"])
        for room, seq in top.items():
            done = await self.client.post(
                "/v1/inbox/read", json={"room": room, "up_to_seq": seq}, headers=self.head(who)
            )
            done.raise_for_status()
        return len(top)


async def push_agent(rig: Rig, who: str, rng: random.Random) -> None:
    while True:
        await rig.read_all(who, wait=2)


async def hook_agent(rig: Rig, who: str, rng: random.Random) -> None:
    while True:
        await rig.sleep(rng.uniform(*TURN_S))
        peek = await rig.client.get("/v1/inbox/peek", headers=rig.head(who))
        if peek.json().get("unread"):
            await rig.read_all(who)


async def doorbell_agent(rig: Rig, who: str, rng: random.Random) -> None:
    while True:
        await rig.sleep(HOST_S)
        if await ladder.collect_doorbells(
            rig.db, [who]
        ):  # what the team host's state report gets back
            await rig.sleep(DOORBELL_TURN_S)
            await rig.read_all(who)


async def offline_agent(rig: Rig, who: str, rng: random.Random) -> None:
    await asyncio.Event().wait()


AGENTS = {
    "push": push_agent,
    "hook": hook_agent,
    "doorbell": doorbell_agent,
    "offline": offline_agent,
}


async def sender(rig: Rig, kind: str, n: int, rng: random.Random) -> None:
    for i in range(n):
        await rig.sleep(rng.uniform(*GAP_S))
        sent = await rig.client.post(
            f"/v1/dm/{kind}-agent/messages",
            json={"body": f"measure {i}"},
            headers=rig.head(f"{kind}-sender"),
        )
        sent.raise_for_status()


async def team_of_one(db: Database, agent: str) -> None:
    """The doorbell is only ever asked for a non-lead member of a running team that reported itself idle."""
    async with db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('lat','Latency','mini','running',?,?)",
            (now(), now()),
        )
        await c.execute(
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('lat',?,'Engineer','sonnet',?)",
            (agent, now()),
        )
        await c.execute(
            "INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('lat',?,'idle',?)",
            (agent, now()),
        )


async def measure(db: Database, kind: str, scale: float) -> dict[str, Any]:
    rows = await db.fetchall(
        "SELECT (julianday((SELECT MIN(e.at) FROM receipt_events e WHERE e.agent_id=? AND e.room_id=m.room_id AND e.seq>=m.seq"
        " AND e.kind='read')) - julianday(m.created_at)) * 86400.0 AS s, m.seq AS seq FROM messages m WHERE m.sender_id=?",
        (f"{kind}-agent", f"{kind}-sender"),
    )
    read = [max(r["s"], 0.0) * scale for r in rows if r["s"] is not None]
    items = await db.fetchall("SELECT fired FROM ladder_items WHERE agent_id=?", (f"{kind}-agent",))
    rung = [i["fired"].split(",") for i in items]
    return {
        "sent": len(rows),
        "read": len(read),
        "p50_s": round(stats._percentile(read, 0.5), 1) if read else None,  # noqa: SLF001
        "p95_s": round(stats._percentile(read, 0.95), 1) if read else None,  # noqa: SLF001
        "reached_doorbell_rung": sum("3" in f for f in rung),
        "reached_home_card": sum("5" in f for f in rung),
    }


async def arm(ladder_on: bool, scale: float, messages: int, seed: int) -> dict[str, dict[str, Any]]:
    saved = (dict(ladder.TIMEOUTS), ladder.DOORBELL_STALE_S, ladder.DOORBELL_GAP_S)
    ladder.TIMEOUTS.update({k: v / scale for k, v in saved[0].items()})
    ladder.DOORBELL_STALE_S, ladder.DOORBELL_GAP_S = saved[1] / scale, saved[2] / scale
    try:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(
                Settings(db_path=str(Path(tmp) / "lat.db"), reaper_interval_s=0, wake_ladder=False)
            )
            server = uvicorn.Server(
                uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="on")
            )
            serving = asyncio.create_task(server.serve())
            while not server.started:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
            port = server.servers[0].sockets[0].getsockname()[1]
            db: Database = app.state.db
            await service.create_permanent(
                db,
                None,
                id="ayman",
                kind="human",
                tier="owner",
                scopes=sorted(sc.ALL_SCOPES),
                allow_owner=True,
            )
            tokens = {}
            for kind in KINDS:
                for who in (f"{kind}-agent", f"{kind}-sender"):
                    made = await service.create_permanent(
                        db, "latency", id=who, kind="claude_code", tier="local", scopes=WORK
                    )
                    tokens[who] = made.token
            await team_of_one(db, "doorbell-agent")
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
                rig = Rig(client, db, tokens, scale)
                background = []
                if ladder_on:
                    await ladder.sweep(db)  # the cursor starts before the first message
                    background.append(asyncio.create_task(ladder.loop(db, every_s=SWEEP_S / scale)))
                background += [
                    asyncio.create_task(AGENTS[k](rig, f"{k}-agent", random.Random(f"{seed}-{k}")))
                    for k in KINDS
                ]
                await asyncio.gather(
                    *(sender(rig, k, messages, random.Random(f"{seed}-send-{k}")) for k in KINDS)
                )
                # long enough for the last message to climb every rung (30 s + 2 min + 5 min + 10 min)
                await rig.sleep(sum(saved[0].values()) + 120)
                for task in background:
                    if task.done() and task.exception():
                        raise RuntimeError("a scripted agent failed") from task.exception()
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                out = {kind: await measure(db, kind, scale) for kind in KINDS}
            server.should_exit = True
            await serving
            return out
    finally:
        ladder.TIMEOUTS.update(saved[0])
        ladder.DOORBELL_STALE_S, ladder.DOORBELL_GAP_S = saved[1], saved[2]


def table(
    off: dict[str, dict[str, Any]], on: dict[str, dict[str, Any]], scale: float, messages: int
) -> str:
    def cell(v: Any) -> str:
        return "never" if v is None else str(v)

    lines = [
        f"# W2-9 wake latency (throwaway hub, scripted agents, time compressed {scale:g}x, {messages} messages per kind)",
        "Seconds are real-world equivalents: message created -> read.",
        "",
        "| agent kind | ladder | read / sent | p50 s | p95 s | doorbell rung | Home card |",
        "|---|---|---|---|---|---|---|",
    ]
    for kind in KINDS:
        for name, got in (("off", off[kind]), ("on", on[kind])):
            lines.append(
                f"| {kind} | {name} | {got['read']}/{got['sent']} | {cell(got['p50_s'])} | {cell(got['p95_s'])}"
                f" | {got['reached_doorbell_rung']} | {got['reached_home_card']} |"
            )
    return "\n".join(lines) + "\n"


async def run(scale: float, messages: int, seed: int) -> str:
    off = await arm(False, scale, messages, seed)
    on = await arm(True, scale, messages, seed)
    return table(off, on, scale, messages)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="wake latency per agent kind, ladder off vs on")
    p.add_argument("--scale", type=float, default=20.0)
    p.add_argument("--messages", type=int, default=12)
    p.add_argument("--seed", type=int, default=9)
    p.add_argument("--out", default="")
    a = p.parse_args(argv)
    if not 1 <= a.scale <= 200 or not 1 <= a.messages <= 25:
        p.error("--scale 1-200, --messages 1-25 (a sender's rate limit is 30 a minute)")
    report = asyncio.run(run(a.scale, a.messages, a.seed))
    print(report)
    if a.out:
        Path(a.out).write_text(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

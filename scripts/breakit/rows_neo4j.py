"""Faults of Neo4j, on a second Neo4j of the drill's own: same program as the live one, its own conf, store, logs and port."""

from __future__ import annotations

import os
import shutil
import signal
import time
from pathlib import Path

from ops import keeper_look as eyes
from scripts.breakit import copy, guard
from scripts.breakit.rows import GREEN, RED, Result, keeper_lines, row, said_since

PORT = 18787
NEO4J = "/opt/homebrew/opt/neo4j/bin/neo4j"
LIBEXEC_CONF = Path("/opt/homebrew/opt/neo4j/libexec/conf")
FOLDERS = ("data", "logs", "run", "import", "plugins", "dumps")


def conf(root: Path) -> str:
    """Every folder Neo4j writes to is set, each inside `root`: a default would be the installed one's."""
    lines = [
        f"server.directories.{name}={root / name}"
        for name in ("data", "logs", "run", "import", "plugins")
    ]
    lines += [
        f"server.directories.transaction.logs.root={root / 'data' / 'transactions'}",
        f"server.directories.dumps.root={root / 'dumps'}",
        "server.default_listen_address=127.0.0.1",
        "server.bolt.enabled=true",
        f"server.bolt.listen_address=127.0.0.1:{guard.port(PORT)}",
        "server.http.enabled=false",
        "server.https.enabled=false",
        "dbms.security.auth_enabled=false",
        "server.memory.heap.initial_size=256m",
        "server.memory.heap.max_size=256m",
        "server.memory.pagecache.size=64m",
    ]
    return "\n".join(lines) + "\n"


def answering() -> bool:
    return guard.listening(PORT)


def ensure(c: copy.Copy) -> None:
    if not c.loaded("neo4j"):
        root = guard.inside(c.root / "neo4j", c.root)
        for name in (*FOLDERS, "conf"):
            (root / name).mkdir(parents=True, exist_ok=True)
        (root / "conf" / "neo4j.conf").write_text(conf(root))
        for name in ("server-logs.xml", "user-logs.xml"):
            shutil.copy(LIBEXEC_CONF / name, root / "conf" / name)
        guard.port(PORT, free=True)
        env = c.env(NEO4J_CONF=str(root / "conf"))
        c.start_job("neo4j", [NEO4J, "console"], env)
    if copy.wait_for(answering, 180, 2) is None:
        raise RuntimeError(f"the drill's Neo4j does not answer (see {c.logs / 'neo4j.log'})")
    c.note_family("neo4j")


@row("neo4j-crash", "Neo4j", "kill -9 of Neo4j")
def neo4j_crash(c: copy.Copy, r: Result) -> None:
    ensure(c)
    old, t0 = c.family("neo4j")[-1], time.time()
    os.kill(old, signal.SIGKILL)
    took = copy.wait_for(
        lambda: (
            c.family("neo4j")[-1:] not in ([], [old])
            and copy.ledger.started_at(old) is None
            and answering()
        ),
        180,
        2,
    )
    c.note_family("neo4j")
    r.detected = "at once (launchd sees the exit)"
    r.recovered = f"{took:.0f} s" if took is not None else "not within 180 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


@row("neo4j-hang", "Neo4j", "Neo4j frozen (SIGSTOP)")
def neo4j_hang(c: copy.Copy, r: Result) -> None:
    ensure(c)
    old, t0, before = c.family("neo4j")[-1], time.time(), len(keeper_lines(c))
    os.kill(old, signal.SIGSTOP)

    def back() -> bool:
        family = c.family("neo4j")
        return bool(family) and copy.ledger.started_at(old) is None and eyes.bolt("127.0.0.1", PORT)

    try:
        took = copy.wait_for(back, 660, 2)  # 5 looks, 90 s after TERM, then its start
        c.note_family("neo4j")
        lines = [x for x in keeper_lines(c)[before:] if x.startswith("neo4j")]
        r.detected = "; ".join(x.split(" (")[0] for x in lines) or "not by the keeper"
        r.recovered = f"{took:.0f} s" if took is not None else "not within 660 s"
        r.says = said_since(c, t0)
        r.colour = GREEN if took is not None else RED
    finally:
        if copy.ledger.started_at(old) is not None:
            os.kill(old, signal.SIGCONT)

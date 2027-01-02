"""The keeper's words about another service than the hub (h2-tell): handed to the hub, and straight to the phone when the hub
does not take them in time. The heartbeat is the real one, the phone is the drill's stand-in. The copy's owner has no phone of the
hub's own, so what the hub then does with it (quiet hours, budget) is not seen here: the unit tests have that."""

from __future__ import annotations

import sqlite3
import time

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, row, said_since

NIGHT = "00:00-23:59"  # the copy's quiet hours: it is night whenever the row runs
TELL_S = 60


def _hub(c: copy.Copy, quiet: str) -> None:
    c.stop_job("hub")
    c.start_hub(
        hub_argv(c),
        DRILL_FAULT=str(c.root / "state" / "fault"),
        HUB_ATTENTION="1",
        HUB_ATTENTION_QUIET=quiet,
        HUB_HEARTBEAT_ALERTS=str(c.data / "heartbeat" / "alerts"),
    )
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError(f"the copy's hub did not come back: {c.answer()[1]}")


def _heartbeat(c: copy.Copy) -> None:
    """As copy.start_heartbeat, with a short wait before the words go straight out. A row that runs no Brain gets one that answers (the
    drill's stand-in): else the heartbeat tells Ayman of a Brain that fails, in a row that broke nothing of it."""
    c.stop_job("heartbeat")
    base = f"http://127.0.0.1:{copy.ALARM_PORT}"
    env = c.env(
        HUB_TOKEN_HEARTBEAT=c.tokens["heartbeat"],
        HUB_HEARTBEAT_URL=f"{base}/ping",
        HUB_HEARTBEAT_NTFY=f"{base}/needs-you",
        HUB_HEARTBEAT_HUB_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
        HUB_HEARTBEAT_BRAIN_URL=(
            f"http://127.0.0.1:{copy.BRAIN_PORT}/healthz"
            if c.loaded("brain-mcp")
            else f"{base}/no-brain-in-this-row"
        ),
        HEARTBEAT_TELL_S=str(TELL_S),
    )
    c.start_job("heartbeat", ["/bin/bash", str(c.repo / "scripts" / "heartbeat.sh")], env, every=60)


def _items(c: copy.Copy, name: str) -> list[tuple[str, str | None]]:
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(
            "SELECT state, pushed_at FROM attention_items WHERE subject_key LIKE ?",
            (f"said:%:{name}",),
        ).fetchall()
    finally:
        con.close()


def _say(c: copy.Copy, name: str, text: str) -> None:
    folder = c.data / "run" / "say"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.txt").write_text(text + "\n")


def _waiting(c: copy.Copy) -> list[str]:
    folder = c.data / "heartbeat" / "tell"
    return sorted(p.name for p in folder.glob("*")) if folder.is_dir() else []


def _rings(c: copy.Copy, after: float, words: str) -> int:
    assert c.alarms
    return sum(words in body for _, body in c.alarms.since(after))


@row(
    "keeper-words",
    "heartbeat and hub",
    "the keeper cannot repair another service: once with the hub at work, once with its alert loop stalled",
)
def keeper_words(c: copy.Copy, r: Result) -> None:
    c.stop_job("keeper")  # it would take back a sentence about a service that is in fact well
    _hub(c, NIGHT)
    _heartbeat(c)
    t0 = time.time()
    first, second = "drill: librarian cannot be repaired", "drill: ollama cannot be repaired"
    try:
        _say(c, "keeper-librarian", first)
        taken = copy.wait_for(lambda: _items(c, "keeper-librarian"), 240, 3)
        time.sleep(TELL_S + 75)  # past the wait: a sentence the hub took must not go out as well
        by_phone, items, left = _rings(c, t0, first), _items(c, "keeper-librarian"), _waiting(c)
        at_work = taken is not None and by_phone == 0 and not left and len(items) == 1

        (c.root / "state" / "fault").write_text("stall alerts to you")
        if copy.wait_for(lambda: not (c.root / "state" / "fault").exists(), 30, 1) is None:
            raise RuntimeError("the alert loop did not take the stall")
        t1 = time.time()
        _say(c, "keeper-ollama", second)
        rang = copy.wait_for(lambda: _rings(c, t1, second) > 0, 360, 3)
        time.sleep(130)  # two more runs of the heartbeat
        rings, stalled_left = _rings(c, t1, second), _waiting(c)
        stalled = rang is not None and rang >= TELL_S and rings == 1 and not stalled_left

        _hub(
            c, NIGHT
        )  # the loop works again: it records what already rang, and raises nothing a second time
        copy.wait_for(lambda: _items(c, "keeper-ollama"), 120, 3)
        time.sleep(45)
        after = (_items(c, "keeper-ollama"), _rings(c, t1, second))
        r.detected = (
            f"hub at work: taken by the hub, {by_phone} by phone, {len(items)} item, left {left}"
        )
        r.recovered = (
            f"alert loop stalled: {rings} by phone, after {'never' if rang is None else f'{rang:.0f} s'}, left "
            f"{stalled_left}; loop back: {len(after[0])} item (already rung: {bool(after[0] and after[0][0][1])}), "
            f"{after[1]} by phone in all"
        )
        r.says = said_since(c, t0)
        once = len(after[0]) == 1 and bool(after[0][0][1]) and after[1] == 1
        r.colour = GREEN if at_work and stalled and once else RED
    finally:
        (c.root / "state" / "fault").unlink(missing_ok=True)
        c.stop_job("heartbeat")
        c.start_heartbeat()
        _hub(c, "23:00-07:00")
        c.start_keeper()

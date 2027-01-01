"""The keeper's words about another service than the hub (h2-tell): handed to the hub, which holds them under the quiet hours;
straight to the phone when the hub does not take them in time. The heartbeat is the real one, the phone is the drill's stand-in."""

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
    """As copy.start_heartbeat, with a short wait before the words go straight out."""
    c.stop_job("heartbeat")
    base = f"http://127.0.0.1:{copy.ALARM_PORT}"
    env = c.env(
        HUB_TOKEN_HEARTBEAT=c.tokens["heartbeat"],
        HUB_HEARTBEAT_URL=f"{base}/ping",
        HUB_HEARTBEAT_NTFY=f"{base}/needs-you",
        HUB_HEARTBEAT_HUB_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
        HUB_HEARTBEAT_BRAIN_URL=f"http://127.0.0.1:{copy.BRAIN_PORT}/healthz",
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
    "the keeper cannot repair another service at night, and then with the hub's alert loop stalled",
)
def keeper_words(c: copy.Copy, r: Result) -> None:
    _hub(c, NIGHT)
    _heartbeat(c)
    t0 = time.time()
    first, second = "drill: librarian cannot be repaired", "drill: ollama cannot be repaired"
    try:
        _say(c, "keeper-librarian", first)
        taken = copy.wait_for(lambda: _items(c, "keeper-librarian"), 240, 3)
        time.sleep(TELL_S + 75)  # past the wait: a sentence the hub took must not go out as well
        night_rings, night_item, left = (
            _rings(c, t0, first),
            _items(c, "keeper-librarian"),
            _waiting(c),
        )
        night = (
            taken is not None
            and night_rings == 0
            and not left
            and [s for s, _ in night_item] == ["queued"]
        )

        (c.root / "state" / "fault").write_text("stall alerts to you")
        if copy.wait_for(lambda: not (c.root / "state" / "fault").exists(), 30, 1) is None:
            raise RuntimeError("the alert loop did not take the stall")
        t1 = time.time()
        _say(c, "keeper-ollama", second)
        rang = copy.wait_for(lambda: _rings(c, t1, second) > 0, 300, 3)
        time.sleep(130)  # two more runs of the heartbeat
        stalled_rings, stalled_left = _rings(c, t1, second), _waiting(c)
        stalled = rang is not None and rang >= TELL_S and stalled_rings == 1 and not stalled_left

        _hub(c, "00:00-00:00")  # morning: no quiet hours, and the alert loop works again
        t2 = time.time()
        copy.wait_for(lambda: _rings(c, t2, first) > 0 and _items(c, "keeper-ollama"), 180, 3)
        time.sleep(45)
        morning = (_rings(c, t2, first), _rings(c, t2, second))
        r.detected = f"at night: kept by the hub, {night_rings} ring(s), item {[s for s, _ in night_item]}, left {left}"
        r.recovered = (
            f"alert loop stalled: {stalled_rings} ring(s), the first after "
            f"{'none' if rang is None else f'{rang:.0f} s'}; in the morning the held one rang {morning[0]}x, "
            f"the other again {morning[1]}x"
        )
        r.says = said_since(c, t0)
        r.colour = GREEN if night and stalled and morning == (1, 0) else RED
    finally:
        (c.root / "state" / "fault").unlink(missing_ok=True)
        c.start_heartbeat()
        _hub(c, "23:00-07:00")

"""CHAT-SEND-JUMP: in a real browser, on a throwaway hub, every chat surface is sampled once per animation frame.

* after the reader sends a message the feed never moves UP (it used to jump to the top and scroll back down, and the page moved too),
  and it ends at the bottom;
* a message that ARRIVES while the reader is at the bottom is followed to the newest row (a tall one too: the old code measured "am I at
  the bottom" after the row had been added);
* a message that arrives while the reader has scrolled up changes nothing: same scrollTop, the "N new" pill shows.

Surfaces: the main Chat room feed, the DM page, the team page Messages panel (the one that is swapped whole when you send)."""

from __future__ import annotations

import datetime
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.console.browser_page import find_browser

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("console_qa_chat", ROOT / "scripts" / "console_qa.py")
assert SPEC and SPEC.loader
qa = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = qa
SPEC.loader.exec_module(qa)

SAMPLER = """
window.__trace = [];
window.__startTrace = (sel, ms) => {
  window.__trace = []; const t0 = performance.now();
  const tick = () => {
    const f = document.querySelector(sel), t = Math.round(performance.now() - t0);
    window.__trace.push([t, f ? Math.round(f.scrollTop) : null, f ? f.scrollHeight - f.clientHeight : null, Math.round(window.scrollY)]);
    if (t < ms) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
};
"""


def _history(db: Path, room: str, senders: tuple[str, str], n: int = 45) -> None:
    """Enough rows to scroll, of different heights, over a few hours (day separators and grouping both happen)."""
    start = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=3)
    con = sqlite3.connect(db)
    for i in range(n):
        at = (start + datetime.timedelta(minutes=i * 2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        con.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?,?,?,?,?,?)",
            (
                "01HZ" + ("R" if room == "room-general" else "D") + "Z" * 17 + f"{i:04d}",
                room,
                senders[i % 2],
                "text",
                f"history line {i} " + "lorem ipsum dolor sit amet " * (1 + i % 6),
                "[]",
                at,
            ),
        )
    con.commit()
    con.close()


def _check_send(trace: list[list[int]], where: str) -> None:
    tops = [r[1] for r in trace if r[1] is not None]
    ups = [(a, b) for a, b in zip(tops, tops[1:], strict=False) if b < a - 1]
    assert not ups, f"{where}: the feed moved UP after the send: {ups[:5]}"
    assert {r[3] for r in trace} == {trace[0][3]}, f"{where}: the page moved while sending"
    assert abs(trace[-1][1] - trace[-1][2]) <= 2, f"{where}: not at the bottom after the send"


def test_every_chat_surface_follows_new_messages_and_never_jumps_on_send():
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="chat-follow-")).resolve()
    hub = browser = page = None
    try:
        db, port, cdp = tmp / "hub.db", qa.free_port(), qa.free_port()
        owner = qa.hub_cli(tmp, db, "init")
        tokens = {
            a: qa.hub_cli(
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
            for a, k, t, m in qa.AGENTS
        }
        hub = qa.start_hub(tmp, db, port)
        base = f"http://127.0.0.1:{port}"
        qa.wait_for(
            lambda: urllib.request.urlopen(base + "/healthz", timeout=2).status == 200,
            40,
            "the hub",
        )
        qa.seed(base, db, owner, tokens)
        api = httpx.Client(base_url=base, timeout=10)

        def say(who: str, path: str, body: str) -> None:
            for _ in range(30):  # the hub rate-limits a sender: wait it out
                r = api.post(
                    path, headers={"Authorization": f"Bearer {tokens[who]}"}, json={"body": body}
                )
                if r.status_code != 429:
                    r.raise_for_status()
                    return
                time.sleep(1.0)
            raise AssertionError("rate-limited for 30 s")

        say("cc-macbook-dev", "/v1/dm/ayman/messages", "first dm")  # makes the DM room
        dm_room = (
            sqlite3.connect(db)
            .execute("SELECT room_id FROM messages WHERE body='first dm'")
            .fetchone()[0]
        )
        _history(db, "room-general", ("cc-mini-dev", "mini-worker"))
        _history(db, dm_room, ("ayman", "cc-macbook-dev"))

        browser = qa.start_browser(exe, tmp, cdp)
        qa.wait_for(
            lambda: (
                urllib.request.urlopen(f"http://127.0.0.1:{cdp}/json/version", timeout=2).status
                == 200
            ),
            30,
            "the browser",
        )
        page = qa.Page(cdp)
        page.origin = base
        qa.login(page, base, owner)
        page.size(1440, 900, False)

        def enter() -> None:
            page.send(
                "Input.dispatchKeyEvent",
                type="keyDown",
                key="Enter",
                code="Enter",
                windowsVirtualKeyCode=13,
                text="\r",
            )
            page.send(
                "Input.dispatchKeyEvent",
                type="keyUp",
                key="Enter",
                code="Enter",
                windowsVirtualKeyCode=13,
            )

        def sample(feed: str, ms: int, act: Any) -> list[list[int]]:
            page.js(f"window.__startTrace({json.dumps(feed)}, {ms})")
            act()
            page.pump(ms / 1000 + 0.6)
            return page.js("window.__trace")

        def surface(name: str, url: str, feed: str, box: str, poster: Any) -> None:
            f = json.dumps(feed)
            page.goto(base + url, 1.0)
            qa.until(
                page,
                f"!!document.querySelector({f}) && document.querySelector({f}).children.length > 10",
                f"the {name} feed",
            )
            page.pump(1.0)
            page.js(SAMPLER)
            bottom = f"(() => {{ const e = document.querySelector({f}); e.style.scrollBehavior = 'auto'; e.scrollTop = e.scrollHeight; e.style.scrollBehavior = ''; }})()"
            page.js(bottom)
            page.pump(0.8)
            # 1. the reader sends
            page.click(box)
            page.send("Input.insertText", text=f"hello from the {name} test")
            _check_send(sample(feed, 1800, enter), f"{name} send")
            # 2. a (tall) message arrives while at the bottom: followed
            page.js(bottom)
            page.pump(0.8)
            tr = sample(feed, 1500, lambda: poster("arrives at the bottom\n" + "tall line\n" * 6))
            assert abs(tr[-1][1] - tr[-1][2]) <= 2, (
                f"{name}: a message that arrived at the bottom was not followed: {tr[-1]}"
            )
            assert [r[1] for r in tr if r[1] is not None] == sorted(
                r[1] for r in tr if r[1] is not None
            ), f"{name}: moved up on arrival"
            # 3. the reader scrolled up: nothing moves, the pill says so
            page.js(
                f"(() => {{ const e = document.querySelector({f}); e.style.scrollBehavior = 'auto'; e.scrollTop = 200; e.style.scrollBehavior = ''; }})()"
            )
            page.pump(0.8)
            tr = sample(feed, 1500, lambda: poster("arrives while scrolled up"))
            assert {r[1] for r in tr} == {200}, (
                f"{name}: the feed moved while the reader was scrolled up: {sorted({r[1] for r in tr})}"
            )
            pill = page.js(
                "(() => { const p = document.querySelector('.jump'); return p ? [p.hidden, p.textContent] : null; })()"
            )
            assert pill and pill[0] is False and "new" in pill[1], f"{name}: no pill: {pill}"

        def post_room(body: str) -> None:
            say("cc-mini-dev", "/v1/rooms/room-general/messages", body)

        def post_dm(body: str) -> None:
            say("cc-macbook-dev", "/v1/dm/ayman/messages", body)

        surface(
            "team-panel", "/dashboard/work/teams/qa-team", "#msgfeed", "#msgform textarea", post_dm
        )
        surface(
            "channels-room",
            "/dashboard/channels/room-general",
            "#feed",
            qa.q("post-body"),
            post_room,
        )
        surface("dm-page", "/dashboard/dm/cc-macbook-dev", "#feed", qa.q("post-body"), post_dm)
    finally:
        if page is not None:
            page.close()
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)

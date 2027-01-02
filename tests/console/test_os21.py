"""Agent OS v2.1 (TASK-109): task state buttons, thread replies, room create/invite, ping, the Jarvis tile, launcher."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hub.console import service as svc
from tests.console.test_channels import FakeBridge  # noqa: F401
from tests.console.test_console import HX, fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


async def test_thread_reply_from_the_console_sets_thread_root_and_shows_the_quote(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    root, _ = await add_message(hub, "w1", body="question for ayman")
    c = await login(hub)
    r = await c.post(
        "/dashboard/channels/room-general/post",
        data={"body": "my answer", "thread_root": root},
        headers=HX,
    )
    assert "sent" in r.text
    row = await hub.db.fetchone("SELECT thread_root FROM messages WHERE body='my answer'")
    assert row["thread_root"] == root
    page = (await c.get("/dashboard/channels/room-general")).text
    # the reply button is drawn by chat.js (hover/focus bar) on a feed that allows replies; the quote preview is server-rendered
    assert 'class="quote"' in page and "question for ayman" in page and "data-can-reply" in page
    assert f'data-id="{root}"' in page
    assert 'name="thread_root"' in page


async def test_create_a_channel_and_invite_an_agent(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    c = await login(hub)
    r = await c.post("/dashboard/channels", data={"name": "ops-lab", "members": ""}, headers=HX)
    assert r.status_code == 204 and r.headers["hx-redirect"].startswith("/dashboard/channels/")
    room_id = r.headers["hx-redirect"].rsplit("/", 1)[1]
    r = await c.post(f"/dashboard/channels/{room_id}/invite", data={"agents": "w1"}, headers=HX)
    assert r.status_code == 204
    m = await hub.db.fetchone("SELECT 1 FROM members WHERE room_id=? AND agent_id='w1'", (room_id,))
    assert m is not None
    r = await c.post(
        f"/dashboard/channels/{room_id}/invite", data={"agents": "nobody-here"}, headers=HX
    )
    assert r.status_code == 200 and "not invited" in r.text
    r = await c.post("/dashboard/channels", data={"name": "BAD NAME!"}, headers=HX)
    assert "not created" in r.text
    assert (await c.post("/dashboard/channels", data={"name": "nohx"})).status_code == 403


async def test_ping_sends_a_dm_and_says_what_the_wake_is(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    c = await login(hub)
    r = await c.post("/dashboard/agents/w1/ping", headers=HX)
    assert r.status_code == 200 and "pinged" in r.text and "no wake configured" in r.text
    assert await hub.db.fetchone("SELECT 1 FROM messages WHERE body LIKE 'ping from ayman%'")
    assert (await c.post("/dashboard/agents/ghost/ping", headers=HX)).status_code == 404
    page = (await c.get("/dashboard/agents")).text
    assert 'data-status="' in page and 'id="agent-q"' in page and "/ping" in page


async def test_activity_is_a_log_with_a_jarvis_line(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    page = (await c.get("/dashboard/activity")).text
    assert "Jarvis:" in page and 'id="feed"' in page
    # NEEDS-ONE-SOURCE: no second dashboard here: no tiles, no counters, no second "Needs you" list
    assert 'class="launcher"' not in page
    assert 'class="kpis"' not in page
    assert '<section class="wide" id="needs">' not in page


def _jarvis_home(tmp_path: Path, log_text: str | None, age_s: float = 5.0) -> Path:
    la = tmp_path / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    log = tmp_path / "w.log"
    (la / f"{svc.JARVIS_LABEL}.plist").write_text(
        f"<plist><dict><key>StandardOutPath</key><string>{log}</string></dict></plist> & not well formed"
    )
    if log_text is not None:
        log.write_text(log_text)
        t = time.time() - age_s
        os.utime(log, (t, t))
    return tmp_path


def test_jarvis_tile_reads_only_files(tmp_path):
    assert svc.jarvis_files(tmp_path)["text"] == "not installed"
    h = _jarvis_home(tmp_path / "a", None)
    assert svc.jarvis_files(h)["text"] == "no log"
    h = _jarvis_home(tmp_path / "b", "ready\nlistening for the wake word\n")
    assert svc.jarvis_files(h)["text"] == "listening" and svc.jarvis_files(h)["state"] == "ok"
    h = _jarvis_home(
        tmp_path / "c",
        "waiting for the microphone: JARVIS_INPUT_DEVICE='T59' matches no input device\n",
    )
    got = svc.jarvis_files(h)
    assert (
        got["text"] == "mic missing"
        and got["state"] == "warn"
        and "T59" not in str(got)
        and str(tmp_path) not in str(got)
    )
    h = _jarvis_home(tmp_path / "d", "state: muted\n")
    assert svc.jarvis_files(h)["text"] == "muted"
    h = _jarvis_home(tmp_path / "e", "ok\n", age_s=3600)
    assert svc.jarvis_files(h)["text"] == "quiet"


async def test_a_long_message_is_in_the_page_whole_and_never_folded(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    await add_message(hub, "w1", body="x" * 300)
    c = await login(hub)
    page = (await c.get("/dashboard/channels/room-general")).text
    # Ayman, 30 Dec 2026: no "Show more". Only a really long message scrolls in its bubble (chat.css, .mtext)
    assert (
        'class="mtext"' in page
        and "x" * 300 in page
        and "<details" not in page.split('id="feed"')[1].split("</ul>")[0]
    )
    js = _static("chat.js")
    assert "Show more" not in js and "clamp" not in js


async def test_passport_on_the_agent_card_and_in_the_detail_drawer(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    row = await hub.db.fetchone("SELECT passport_no FROM agents WHERE id='w1'")
    number = row["passport_no"]
    assert number and number.startswith("AH-")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET purpose=? WHERE id='w1'", ("<b>hi</b> be nice",))
    c = await login(hub)
    page = (await c.get("/dashboard/agents")).text
    card = page.split('data-name="w1')[1].split("</article>")[0]
    assert (
        number not in card and "be nice" not in card
    )  # TASK-212: in the Details popup, not on the card
    drawer = (await c.get("/dashboard/agents/w1/drawer")).text
    assert number in drawer and f'data-copy="{number}"' in drawer and "self-declared" in drawer
    assert (
        "&lt;b&gt;hi&lt;/b&gt; be nice" in drawer and "<b>hi</b>" not in drawer
    )  # peer-authored: escaped


def _static(name: str) -> str:
    return (Path(__file__).resolve().parents[2] / "hub" / "dashboard" / "static" / name).read_text()


async def test_chat_composer_stacks_under_a_scrolling_feed_and_enter_sends(hub):
    """TASK-129: the feed and the composer share one flex column (no sticky composer over the feed), and the one
    composer script sends on Enter, not on Shift+Enter or during IME composition or when blank."""
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    page = (await c.get("/dashboard/channels/room-general")).text
    chat = page.split('<div class="chat cp-chat">')[1]
    assert chat.index('id="feed"') < chat.index('id="post-form"') < chat.index("</div>")
    css, js = _static("os.css"), _static("os.js")
    assert "position:sticky; bottom" not in css and ".chat > #feed.bubbles" in css
    assert 'e.key !== "Enter"' in js and "e.shiftKey" in js and "e.isComposing" in js
    assert "t.value.trim()" in js and "requestSubmit" in js and "nearBottom()" in js

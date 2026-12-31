"""Screenshot proof of the Agent OS console (TASK-104): a throwaway dev hub + a headless browser over CDP, PIN login with REAL
typed input, every page at desktop (1440) and phone (390) size, dark and light, the phone's "More" sheet, the Cmd-K palette and
a DM sent from an agent card.

    uv run python scripts/os_demo.py [--out DIR] [--browser PATH]

Reuses scripts/console_qa.py (dev hub, fixtures, CDP client); never touches the production hub, its database or its tokens.
Exit 0 = every step passed (or SKIP: no browser), 1 = a step failed, 2 = setup error."""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import console_qa as q  # noqa: E402

PIN = "482913"
SIZES = (("desktop", 1440, 900, False), ("phone", 390, 844, True))


def pin_set(tmp: Path, db: Path) -> None:
    r = subprocess.run(
        [sys.executable, "-m", "hub", "os-pin", "set", "--pin", PIN, "--db", str(db)], cwd=q.REPO, capture_output=True,
        text=True, timeout=60, env=q.clean_env({"PYTHONPATH": str(q.REPO)}), check=False,
    )  # fmt: skip
    if r.returncode != 0:
        raise q.QaError("os-pin set failed: " + (r.stderr or r.stdout)[-200:])


class Steps:
    def __init__(self, p: Any, base: str, out: Path) -> None:
        self.p, self.base, self.out, self.rows = p, base, out, []

    def run(self, name: str, fn: Any, shot: str | None = None) -> None:
        self.p.problems.clear()
        try:
            note = fn() or "ok"
            ok = not self.p.problems
            note = note if ok else note + " | " + "; ".join(self.p.problems[:2])
        except Exception as e:  # noqa: BLE001
            ok, note = False, f"{type(e).__name__}: {e}"
        if shot:
            with contextlib.suppress(Exception):
                self.p.shot(self.out / shot)
        self.rows.append((name, ok, note))


def add_calm_fixtures(db: Path) -> None:
    """TASK-118 data: unread DMs to ayman from a real agent and from test traffic, plus three 'left (expired)' #ops lines."""
    import sqlite3

    con = sqlite3.connect(db, timeout=30)
    ts = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
    for sender, n in (("spectre", 4), ("redteam", 31)):
        room = f"dm:ayman:{sender}"
        con.execute(
            "INSERT OR IGNORE INTO rooms(id, name, kind, created_by, created_at) VALUES (?, NULL, 'dm', ?, '2026-01-01T00:00:00.000Z')",
            (room, sender),
        )
        for a in ("ayman", sender):
            con.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member','2026-01-01T00:00:00.000Z')",
                (room, a),
            )
        for i in range(n):
            con.execute(
                f"INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,'text',?, {ts})",
                (f"01CALM{sender[:4].upper()}{i:016d}", room, sender, f"hello {i}"),
            )
    for i in range(3):
        con.execute(
            f"INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,'room-ops','system','system',?, {ts})",
            (
                f"01CALMEXPIRED{i:013d}"[:26],
                f"agent cc-mini-agent-infra-{i}{i}{i}{i} left (expired)",
            ),
        )
    con.commit()
    con.close()


def run(out: Path, browser: str) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="os-demo-")).resolve()
    hub = br = page = None
    try:
        db = tmp / "hub.db"
        port, cdp = q.free_port(), q.free_port()
        owner = q.hub_cli(tmp, db, "init")
        tokens = {
            a: q.hub_cli(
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
            for a, k, t, m in q.AGENTS
        }
        q.hub_cli(tmp, db, "agent", "create", "redteam", "--kind", "sdk_worker", "--tier", "public")
        pin_set(tmp, db)
        hub = q.start_hub(tmp, db, port)
        base = f"http://127.0.0.1:{port}"
        q.wait_for(
            lambda: urllib.request.urlopen(base + "/healthz", timeout=2).status == 200,
            40,
            "the dev hub",
        )
        q.seed(base, db, owner, tokens)
        add_calm_fixtures(db)
        br = q.start_browser(browser, tmp, cdp)
        q.wait_for(
            lambda: (
                urllib.request.urlopen(f"http://127.0.0.1:{cdp}/json/version", timeout=2).status
                == 200
            ),
            30,
            "the browser",
        )
        page = q.Page(cdp)
        page.origin = base
        out.mkdir(parents=True, exist_ok=True)
        s = Steps(page, base, out)
        for size, w, h, mobile in SIZES:
            page.size(w, h, mobile)
            page.send("Network.clearBrowserCookies")

            def login_page() -> str:
                page.goto(base + "/os/login", 0.5)
                assert page.js("!!document.querySelector('input[name=pin]')"), "no PIN field"
                return "PIN page renders"

            def wrong_pin() -> str:
                page.type_text("input[name=pin]", "000000")
                page.click("button[type=submit]")
                q.wait_for(
                    lambda: "not right" in str(page.js("document.body.innerText")),
                    10,
                    "the error message",
                )
                page.problems[:] = [
                    x for x in page.problems if "401" not in x
                ]  # the refusal itself is the expected response
                return "a wrong PIN shows an error and stays on the PIN page"

            def right_pin() -> str:
                page.goto(base + "/os/login", 0.4)
                page.type_text("input[name=pin]", PIN)
                page.click("button[type=submit]")
                q.wait_for(
                    lambda: page.js("location.pathname") == "/dashboard",
                    15,
                    "the console after the PIN",
                )
                page.pump(1.0)
                return "the right PIN, typed, opens the console"

            s.run(f"{size}: pin page", login_page, f"login-{size}.png")
            s.run(f"{size}: wrong pin", wrong_pin, f"login-wrong-{size}.png")
            s.run(f"{size}: right pin", right_pin, f"home-{size}.png")
            for name, path, must in (
                ("chat", "/dashboard/channels", "#general"),
                ("room", "/dashboard/channels/room-general", "console qa started"),
                ("agents", "/dashboard/agents", "cc-mini-dev"),
                ("work", "/dashboard/work", "ship agent-infra v1"),
                ("brain", "/dashboard/brain", "brain"),
                ("security", "/dashboard/security", "global pause"),
                ("setup", "/dashboard/setup", "connect your apps"),
            ):

                def visit(path=path, must=must) -> str:
                    page.goto(base + path, 1.0)
                    txt = str(page.js("document.body.innerText")).lower()
                    assert must in txt, f"{must!r} not on {path}"
                    assert page.js(
                        "document.documentElement.scrollWidth <= window.innerWidth + 1"
                    ), "horizontal overflow"
                    return "renders, no horizontal overflow"

                s.run(f"{size}: {name}", visit, f"{name}-{size}.png")
            if mobile:

                def more() -> str:
                    page.goto(base + "/dashboard", 0.6)
                    page.click(".tabbar button[data-act=more]")
                    page.pump(0.5)
                    assert page.js("document.body.classList.contains('sheet-open')")
                    return "the More sheet opens from the tab bar"

                s.run("phone: more sheet", more, "more-sheet-phone.png")
                page.js("document.body.classList.remove('sheet-open')")
            else:

                def palette() -> str:
                    page.goto(base + "/dashboard", 0.6)
                    page.js(
                        "document.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true,bubbles:true}))"
                    )
                    page.pump(0.4)
                    page.send("Input.insertText", text="mini")
                    page.pump(0.6)
                    assert page.js("document.getElementById('palette').open"), "palette closed"
                    assert (
                        "mini"
                        in str(page.js("document.querySelector('#palette ul').innerText")).lower()
                    )
                    return "Ctrl-K opens the palette, typing filters it"

                s.run("desktop: palette", palette, "palette-desktop.png")
                page.js("document.getElementById('palette').close()")

            def dm(mobile=mobile, size=size) -> str:
                page.goto(base + "/dashboard/agents", 0.8)
                who = (
                    "mini-worker" if not mobile else "cc-macbook-dev"
                )  # no DM with it yet: the composer page first
                page.click(f'a.btn.primary[href$="/{who}"]')
                q.wait_for(
                    lambda: "/dashboard/dm/" in str(page.js("location.pathname")), 10, "the DM page"
                )
                page.type_text("#post-form textarea", f"hello from the {size} demo")
                page.click("#post-form button.primary")
                q.wait_for(
                    lambda: "/dashboard/channels/dm:" in str(page.js("location.pathname")),
                    15,
                    "the DM room",
                )
                page.pump(1.0)
                assert f"hello from the {size} demo" in str(page.js("document.body.innerText"))
                return "Message button -> composer -> sent -> the DM room shows my bubble"

            s.run(f"{size}: dm from an agent card", dm, f"dm-{size}.png")

            def launcher() -> str:
                page.goto(base + "/dashboard", 0.8)
                assert page.js("document.querySelectorAll('.launcher .app').length") == 6
                assert (
                    "jarvis"
                    in str(page.js("document.querySelector('.launcher').innerText")).lower()
                )
                return "home is an app launcher: 6 tiles incl. Jarvis status"

            s.run(f"{size}: launcher home", launcher, f"launcher-{size}.png")

            def task_buttons() -> str:
                page.goto(base + "/dashboard/work", 0.8)
                assert page.js("document.querySelectorAll('.task-actions').length") > 0, (
                    "no task actions"
                )
                page.click(".task-actions button[value=working]")
                page.pump(1.0)
                txt = str(page.js("document.body.innerText")).lower()
                assert "task working" in txt or "not done" in txt, "no result line after the click"
                return "a task card's Claim button moves it (or says exactly why not)"

            s.run(f"{size}: task state buttons", task_buttons, f"work-actions-{size}.png")

            def reply(size=size) -> str:
                page.goto(base + "/dashboard/channels/room-general", 0.8)
                page.js("document.querySelector('button.reply').click()")
                page.pump(0.3)
                assert page.js("!document.getElementById('reply-bar').hidden"), "reply bar hidden"
                page.type_text("#post-form textarea", f"threaded reply from the {size} demo")
                page.click("#post-form button.primary")
                page.pump(1.2)
                page.goto(base + "/dashboard/channels/room-general", 0.8)
                assert page.js("document.querySelectorAll('.bubbles .quote').length") > 0, (
                    "no quote"
                )
                return "Reply -> sent in the thread -> the bubble quotes what it answers"

            s.run(f"{size}: thread reply", reply, f"reply-{size}.png")

            def composer(size=size) -> str:
                def key(k: str, code: int, mods: int = 0, text: str = "") -> None:
                    for typ in ("keyDown", "keyUp"):
                        page.send(
                            "Input.dispatchKeyEvent",
                            type=typ,
                            key=k,
                            code=k,
                            windowsVirtualKeyCode=code,
                            modifiers=mods,
                            **({"text": text} if text and typ == "keyDown" else {}),
                        )

                page.goto(base + "/dashboard/channels/room-general", 0.8)
                n0 = page.js("document.querySelectorAll('.bubbles li[data-id]').length")
                page.click("#post-form textarea")
                key("Enter", 13, 0, "\r")  # empty: nothing is sent
                page.pump(0.6)
                assert page.js("document.querySelectorAll('.bubbles li[data-id]').length") == n0, (
                    "empty Enter sent"
                )
                page.type_text("#post-form textarea", "line one")
                key("Enter", 13, 8, "\r")  # Shift+Enter: a newline, not a send
                page.send("Input.insertText", text="line two")
                page.pump(0.4)
                v = str(page.js("document.querySelector('#post-form textarea').value"))
                assert "line one" in v and "\n" in v and "line two" in v, f"shift-enter: {v!r}"
                key("Enter", 13, 0, "\r")  # Enter: sends both lines
                page.pump(1.2)
                for i in range(10):  # fill the feed so it has to scroll
                    page.type_text("#post-form textarea", f"filler {i}: " + "text " * 25)
                    key("Enter", 13, 0, "\r")
                    page.pump(0.5)
                page.goto(base + "/dashboard/channels/room-general", 0.8)
                page.pump(0.5)
                page.type_text("#post-form textarea", f"the newest message from the {size} demo")
                key("Enter", 13, 0, "\r")
                page.pump(1.5)
                geo = page.js(
                    "(() => { const f = document.getElementById('feed'), p = document.getElementById('post-form'),"
                    " l = f.lastElementChild, fb = f.getBoundingClientRect(), pb = p.getBoundingClientRect(), lb = l.getBoundingClientRect();"
                    " return {feed_bottom: fb.bottom, post_top: pb.top, last_bottom: lb.bottom, last_text: l.innerText,"
                    " scrollable: f.scrollHeight > f.clientHeight, at_bottom: f.scrollHeight - f.scrollTop - f.clientHeight < 4,"
                    " page_x: document.documentElement.scrollWidth > innerWidth}; })()"
                )
                assert geo["feed_bottom"] <= geo["post_top"] + 1, (
                    f"composer overlaps the feed: {geo}"
                )
                assert geo["last_bottom"] <= geo["feed_bottom"] + 1, (
                    f"newest message is cut off: {geo}"
                )
                assert (
                    "newest message" in geo["last_text"] and geo["scrollable"] and geo["at_bottom"]
                ), geo
                assert not geo["page_x"], "horizontal page scroll"
                return "Enter sends, Shift+Enter is a newline, blank Enter does nothing; feed scrolls in its own area, composer sits below it, newest message fully visible"

            s.run(f"{size}: composer + feed", composer, f"composer-{size}.png")

            def filter_and_ping() -> str:
                page.goto(base + "/dashboard/agents", 0.8)
                page.type_text("#agent-q", "mini")
                page.pump(0.4)
                shown = str(page.js("document.getElementById('agent-count').innerText"))
                assert " of " in shown and not shown.startswith("0 of"), shown
                page.click(".agent-card:not([hidden]) form[hx-post$='/ping'] button")
                page.pump(1.2)
                assert (
                    "pinged" in str(page.js("document.body.innerText")).lower()
                    or "not pinged" in str(page.js("document.body.innerText")).lower()
                )
                return f"search filters the cards ({shown}); Ping reports its result"

            s.run(f"{size}: agent search + ping", filter_and_ping, f"agents-filter-{size}.png")

            def passport_sheet() -> str:
                page.goto(base + "/dashboard/agents", 0.8)
                assert page.js("document.querySelectorAll('.agent-card .pp-no').length") > 0, (
                    "no passport"
                )
                n = str(page.js("document.querySelector('.agent-card .pp-no').innerText"))
                assert n.startswith("AH-"), n
                page.js("document.querySelector('.agent-card button[hx-get$=drawer]').click()")
                page.pump(1.0)
                assert page.js("document.querySelectorAll('#drawer .passport').length") == 1, (
                    "no passport in the sheet"
                )
                return f"card shows {n} with a Copy button; the detail sheet has the full passport"

            s.run(f"{size}: passport on card + sheet", passport_sheet, f"passport-{size}.png")

            def long_text(size=size) -> str:
                page.goto(base + "/dashboard/channels/room-general", 0.8)
                page.type_text("#post-form textarea", "Q" * 2000)
                page.click("#post-form button.primary")
                page.pump(1.5)
                page.goto(base + "/dashboard/channels/room-general", 0.8)
                tall = page.js(
                    "Math.max(0, ...Array.from(document.querySelectorAll('.bubbles li')).map(e => e.getBoundingClientRect().height))"
                )
                assert tall < 320, f"a chat bubble is {tall}px tall"
                page.goto(base + "/dashboard", 0.8)
                for sel, cap in ((".need", 260), ("#feed li", 300), (".line", 260)):
                    h = page.js(
                        f"Math.max(0, ...Array.from(document.querySelectorAll('{sel}')).map(e => e.getBoundingClientRect().height))"
                    )
                    dbg = page.js(
                        "Array.from(document.querySelectorAll('.need')).filter(e => e.getBoundingClientRect().height > 200).slice(0,1).map(e => Array.from(e.children).map(c => c.tagName + ':' + Math.round(c.getBoundingClientRect().width) + ':' + getComputedStyle(c).display).join(' | ') + ' // ' + getComputedStyle(e).display + ' ' + Math.round(e.getBoundingClientRect().width)).join()"
                    )
                    assert h < cap, f"{sel}: {h}px tall (cap {cap}) {dbg}"
                assert page.js("document.documentElement.scrollWidth <= window.innerWidth + 1")
                return "a 2000-char unbroken string stays clamped in bubbles, Needs, #ops and live activity"

            s.run(f"{size}: long unbroken text", long_text, f"long-text-{size}.png")

            def calm_needs(size=size) -> str:
                page.goto(base + "/dashboard", 1.0)
                txt = str(page.js("document.getElementById('needs-list').innerText")).lower()
                assert "expired session agents" in txt and "left (expired)" not in txt, (
                    "expired lines not collapsed"
                )
                assert "test traffic" in txt and "spectre" in txt
                n = page.js("document.querySelectorAll('.need').length")
                assert n <= 9, f"{n} needs cards"
                return "Needs-you: per-sender DM breakdown, test traffic collapsed, expired agents in one line"

            s.run(f"{size}: calm needs-you", calm_needs, f"calm-needs-{size}.png")

            def pills(size=size, mobile=mobile) -> str:
                widths = ((1280, 800), (1440, 900)) if not mobile else ((390, 844),)
                for w, h in widths:
                    page.size(w, h, mobile)
                    page.goto(base + "/dashboard", 0.8)
                    over = page.js(
                        "Array.from(document.querySelectorAll('.top > *, .top .status > *')).filter(e => e.getBoundingClientRect().width > 0 && e.getBoundingClientRect().right > window.innerWidth + 1).length"
                    )
                    assert over == 0, f"{over} header element(s) past the right edge at {w}px"
                    clipped = page.js(
                        "Array.from(document.querySelectorAll('.chips')).some(u => u.scrollWidth > u.clientWidth + 1 && getComputedStyle(u).display !== 'none')"
                    )
                    assert not clipped, f"inline pills clip at {w}px"
                    page.shot(out / f"pills-{w}.png")
                page.size(1440 if not mobile else 390, 900 if not mobile else 844, mobile)
                return "no header element passes the right edge; inline pills do not clip"

            s.run(f"{size}: status pills fit", pills)

            def mark_read() -> str:
                page.goto(base + "/dashboard", 0.8)
                page.js("document.querySelector('.test-traffic summary').click()")
                page.pump(0.3)
                page.click(".test-traffic form button")
                page.pump(1.0)
                assert (
                    "test traffic"
                    not in str(page.js("document.getElementById('needs-list').innerText")).lower()
                )
                return "Mark test traffic read clears the test group, the real DM line stays"

            if mobile:  # last: it clears the test traffic for the rest of the run
                s.run("phone: mark test traffic read", mark_read, "calm-needs-after-phone.png")

            def light() -> str:
                page.goto(base + "/dashboard", 0.6)
                page.js("localStorage.setItem('os-theme','light')")
                page.goto(base + "/dashboard", 0.8)
                assert page.js("document.documentElement.getAttribute('data-theme')") == "light"
                return "light theme applies and is remembered"

            s.run(f"{size}: light theme", light, f"home-light-{size}.png")
            page.js("localStorage.removeItem('os-theme')")
        rows = s.rows
    except q.QaError as e:
        print(f"setup error: {e}", file=sys.stderr)
        return 2
    finally:
        if page is not None:
            page.close()
        q.stop(br)
        q.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
    lines = [f"{'step':<36}result"] + [
        f"{n:<36}{'ok' if ok else 'FAIL'}  {note}" for n, ok, note in rows
    ]
    bad = sum(1 for _, ok, _ in rows if not ok)
    lines.append(f"\n{len(rows) - bad}/{len(rows)} steps passed")
    text = "\n".join(lines)
    print(text)
    (out / "report.txt").write_text(text + "\n")
    print(f"screenshots + report: {out}")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--out", type=Path, help="default: $SD/demo/os-v2/<time>/ or a temp dir")
    ap.add_argument("--browser")
    a = ap.parse_args(argv)
    try:
        import websockets.sync.client  # noqa: F401
    except ImportError:
        print("SKIP: the `websockets` package is not installed (uv sync)")
        return 0
    exe = q.find_browser(a.browser)
    if exe is None:
        print(
            "SKIP: no Chromium-family browser found (Edge, Chrome or Chromium; or set CONSOLE_QA_BROWSER)"
        )
        return 0
    sd = os.environ.get("SD")
    out = a.out or (
        Path(sd) / "demo" / "os-v2" / time.strftime("%Y%m%d-%H%M%S")
        if sd
        else Path(tempfile.gettempdir()) / "os-demo"
    )
    return run(out, exe)


if __name__ == "__main__":
    sys.exit(main())

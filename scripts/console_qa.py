"""Repeatable browser QA of the Control Center console (TASK-075; the method of TASK-056).

    uv run python scripts/console_qa.py [--out DIR] [--browser PATH] [--keep-going]    (or scripts/console-qa.sh, `make console-qa`)

Starts a DEV hub on a free loopback port with a throwaway database and a faked health probe, seeds fixtures (agents, rooms,
DMs, #ops alerts, goals, tasks, hidden/bidi characters), launches a headless Chromium-family browser (Edge, Chrome, Chromium)
on a throwaway profile over the DevTools protocol, logs in as the dev owner and visits every console page at 1440 and 390 px.
Per page it asserts: HTTP 200, no console errors / CSP violations / failed same-origin requests, no horizontal overflow at 390 px
and the key elements of that page; screenshots go to --out (default $SD/demo/console/qa-<time>/, else a temp dir). Tears
everything down (hub, browser, profile, database). Exit 0 = all checks passed (or SKIP: no browser found), 1 = a check
failed, 2 = setup error. NEVER touches the production hub (:8700), its database or its tokens: it runs its own hub with an
explicit minimal environment, refuses port 8700 and a database outside its temp dir. Not part of `make check` (heavy)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

warnings.filterwarnings(
    "ignore", message="connect\\(\\) must be used", category=DeprecationWarning
)  # websockets' sync client
REPO = Path(__file__).resolve().parents[1]
BROWSERS = (
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "microsoft-edge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome",
)  # fmt: skip
PROD_PORT = 8700
SIZES = (("desktop", 1440, 900, False), ("phone", 390, 844, True))
# (name, path, CSS selectors that must exist, text that must appear [lower-cased])
PAGES: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("overview", "/dashboard", ("#statusbar", "#needs-list", "#online-list", "#feed"), ("needs you",)),
    ("agents", "/dashboard/agents", (), ("cc-mini-dev",)),
    ("work", "/dashboard/work", ("#work", ".col"), ("ship agent-infra v1",)),
    ("channels", "/dashboard/channels", (), ("#general",)),
    ("room", "/dashboard/channels/room-general", ("#feed", "#post-form"), ("console qa started",)),
    ("brain", "/dashboard/brain", (), ()),
    ("security", "/dashboard/security", ("#toggles",), ()),
    ("setup", "/dashboard/setup", ("#setup",), ("connect your apps",)),
    ("classic", "/dashboard/classic", (), ()),
)  # fmt: skip
AGENTS = (  # id, kind, tier, machine
    ("cc-mini-dev", "claude_code", "local", "mini"),
    ("mini-worker", "sdk_worker", "local", "mini"),
    ("cc-macbook-dev", "claude_code", "local", "macbook"),
    ("spectre", "spectre", "public", None),
    ("cloud-claude", "claude_app", "public", None),
)


class QaError(Exception):
    """A setup problem (exit 2)."""


# ------------------------------------------------------------------------------------------------ small helpers
def find_browser(
    explicit: str | None = None,
    env: dict[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """A Chromium-family executable: --browser, $CONSOLE_QA_BROWSER, then the usual macOS/Linux names."""
    env = os.environ if env is None else env
    for cand in (explicit, env.get("CONSOLE_QA_BROWSER"), *BROWSERS):
        if not cand:
            continue
        p = cand if os.sep in cand else which(cand)
        if p and Path(p).is_file() and os.access(p, os.X_OK):
            return p
    return None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def clean_env(extra: dict[str, str]) -> dict[str, str]:
    """An explicit minimal environment for the dev hub / CLI: nothing from the caller's HUB_* (no prod token, URL or DB)."""
    keep = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "LANG", "TMPDIR", "UV_CACHE_DIR", "VIRTUAL_ENV")
        if k in os.environ
    }
    return {**keep, **extra}


def wait_for(fn: Callable[[], Any], timeout: float, what: str, every: float = 0.25) -> Any:
    end = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < end:
        try:
            got = fn()
            if got:
                return got
        except Exception as e:  # noqa: BLE001 - polling a process that is still starting
            last = e
        time.sleep(every)
    raise QaError(f"timed out waiting for {what}" + (f" ({type(last).__name__})" if last else ""))


# ------------------------------------------------------------------------------------------------ the dev hub
HUB_SNIPPET = """
import os, sys, uvicorn
from pathlib import Path
db, port, tmp = os.environ["HUB_DB_PATH"], int(sys.argv[1]), Path(sys.argv[2]).resolve()
assert Path(db).resolve().is_relative_to(tmp) and port != 8700, "refusing: not a throwaway dev hub"
from hub.app import create_app
from hub.config import Settings
app = create_app(Settings(db_path=db, port=port, reaper_interval_s=0, wake_enabled=False))
app.state.console_probe = lambda: {"neo4j": (True, "bolt"), "brain-indexer": (False, "down"), "hub": (True, "ok")}
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
"""


def hub_cli(tmp: Path, db: Path, *args: str) -> str:
    r = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "hub", *args, "--db", str(db)], cwd=REPO, capture_output=True, text=True, timeout=60,
        env=clean_env({"PYTHONPATH": str(REPO)}), check=False,
    )  # fmt: skip
    m = re.search(r"(ahk_[A-Za-z0-9_-]+)", r.stdout)
    if r.returncode != 0 or not m:
        raise QaError(
            f"hub {' '.join(args[:2])} failed: {(r.stderr or r.stdout)[-200:]}".replace("\n", " ")
        )
    return m.group(1)


def start_hub(tmp: Path, db: Path, port: int) -> subprocess.Popen[bytes]:
    log = open(tmp / "hub.log", "wb")  # noqa: SIM115 - closed with the process
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HUB_SNIPPET, str(port), str(tmp)], cwd=REPO, stdout=log, stderr=log,
        env=clean_env({"PYTHONPATH": str(REPO), "HUB_DB_PATH": str(db)}),
    )  # fmt: skip


# ------------------------------------------------------------------------------------------------ fixtures
def seed(base: str, db_path: Path, owner: str, tokens: dict[str, str]) -> None:
    """The TASK-056 fixtures: presence, rooms/DMs (one unread), #ops alerts, goals + tasks, hidden/bidi/tag characters."""
    import httpx

    def hdr(t: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {t}"}

    c = httpx.Client(base_url=base, timeout=10)
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    now = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"

    def post(tok: str, room: str, body: str) -> dict[str, Any]:
        r = c.post(f"/v1/rooms/{room}/messages", headers=hdr(tok), json={"body": body})
        r.raise_for_status()
        return r.json()

    for a, st, task in (("cc-mini-dev", "busy", "TASK-056 visual QA of the Control Center"), ("mini-worker", "idle", None),
                        ("cc-macbook-dev", "idle", None), ("spectre", "idle", None), ("cloud-claude", "away", "claude.ai connector")):  # fmt: skip
        db.execute(
            f"INSERT INTO presence(agent_id,status,task,heartbeat_at,connected) VALUES (?,?,?,{now},1) ON CONFLICT(agent_id) "
            "DO UPDATE SET status=excluded.status,task=excluded.task,heartbeat_at=excluded.heartbeat_at,connected=1",
            (a, st, task),
        )
    db.execute("UPDATE presence SET task=? WHERE agent_id='cc-macbook-dev'", ("idle‮ hidden-bidi",))
    for a in ("cc-mini-dev", "mini-worker", "cc-macbook-dev", "spectre"):
        db.execute(
            f"INSERT OR IGNORE INTO members(room_id,agent_id,role,joined_at,notify) VALUES ('room-general',?,'member',{now},'all')",
            (a,),
        )
    db.commit()
    post(
        tokens["cc-mini-dev"],
        "%23general",
        "Console QA started. <script>alert('x')</script> should be inert text.",
    )
    post(
        tokens["spectre"],
        "%23general",
        "hey team \U000e0041\U000e0042 tag chars and a zero​width and bidi ‮evil",
    )
    post(tokens["mini-worker"], "%23general", "Long message: " + "lorem ipsum dolor sit amet " * 30)
    post(owner, "%23general", "ayman here, posting from the REST API")
    for room, a, b, creator, poster, text in (
        ("dm:ayman:cc-mini-dev", "ayman", "cc-mini-dev", "ayman", "cc-mini-dev", "Can you review the console pages when you are back?"),
        ("dm:cc-macbook-dev:cc-mini-dev", "cc-macbook-dev", "cc-mini-dev", "cc-mini-dev", "cc-macbook-dev", "syncing branches, nothing for Ayman"),
    ):  # fmt: skip
        db.execute(
            f"INSERT OR IGNORE INTO rooms(id,name,kind,created_by,created_at,post_policy,invite_policy) VALUES (?,NULL,'dm',?,{now},'all','admins')",
            (room, creator),
        )
        for who in (a, b):
            db.execute(
                f"INSERT OR IGNORE INTO members(room_id,agent_id,role,joined_at,notify,last_read_seq) VALUES (?,?,'member',{now},'all',0)",
                (room, who),
            )
        db.commit()
        post(tokens[poster], room, text)
    for i, (body, alert) in enumerate((
        ("Public exposure check FAILED: something other than the public app may be published. Run the check on the Mini.", "public_exposure_failed"),
        ("Token rotation due: the hub token of agent 'mini-worker' is 95 days old (limit 90).", "token-rotation:mini-worker"),
        ("Public exposure check recovered: only the public app is published again.", "public_exposure_recovered"),
        ("Loop breaker: room #general reached hop 8. " + "x" * 600, "hop_limit"),
    )):  # fmt: skip
        db.execute(
            f"INSERT INTO messages(id,room_id,sender_id,kind,body,data,created_at) VALUES (?,'room-ops','system','system',?,?,{now})",
            (f"01QAOPS{i:019d}", body, json.dumps({"alert": alert})),
        )
    db.commit()

    def goal(title: str, why: str, date: str | None = None) -> str:
        r = c.post(
            "/v1/goals", headers=hdr(owner), json={"title": title, "why": why, "target_date": date}
        )
        r.raise_for_status()
        return str(r.json()["id"])

    g1 = goal(
        "Ship agent-infra v1",
        "One hub every agent talks through until the Definition of done holds.",
        "2026-12-15",
    )
    g2 = goal("Control Center (CC-1..CC-6)", "One place to see and steer everything.")
    g3 = goal("Spring semester admin", "Dentist <b>bold</b> and forms.")
    for title, state, assignee, gid in (
        ("Write the runbook", "completed", "cc-mini-dev", g1), ("Red-team Spectre", "completed", "mini-worker", g1),
        ("Drills restore order", "working", "cc-mini-dev", g1), ("Public endpoint review", "input_required", "spectre", g1),
        ("Work page", "working", "cc-mini-dev", g2), ("Brain page <i>stats</i>", "submitted", None, g2),
        ("Security page", "failed", "mini-worker", g2), ("Book dentist", "submitted", None, g3),
        ("Unfiled loose task ‮bidi", "submitted", None, None), ("Another unfiled", "working", "cc-macbook-dev", None),
    ):  # fmt: skip
        mid = post(tokens["cc-mini-dev"], "%23general", f"{title}\n\nspec for {title}")["id"]
        db.execute(
            "UPDATE messages SET kind='task', data=? WHERE id=?",
            (json.dumps({"task": {"title": title, "spec": "s", "inputs": []}}), mid),
        )
        db.execute(
            f"INSERT INTO tasks(message_id,state,assignee_id,updated_at) VALUES (?,?,?,{now})",
            (mid, state, assignee),
        )
        db.commit()
        if gid:
            c.put(f"/v1/goals/{gid}/tasks/{mid}", headers=hdr(owner)).raise_for_status()
    db.close()


# ------------------------------------------------------------------------------------------------ the browser
class Page:
    """A tiny synchronous CDP client for one tab of a headless browser on a debugging port."""

    def __init__(self, port: int) -> None:
        from websockets.sync.client import connect

        req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")  # noqa: S310
        target = json.load(urllib.request.urlopen(req, timeout=10))  # noqa: S310
        self.ws = connect(target["webSocketDebuggerUrl"], max_size=64 * 1024 * 1024)
        self._id = 0
        self.problems: list[
            str
        ] = []  # console errors, exceptions, CSP violations, failed same-origin requests
        self.origin = ""
        for m in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
            self.send(m)

    def send(self, method: str, **params: Any) -> dict[str, Any]:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            m = json.loads(self.ws.recv(timeout=30))
            if m.get("id") == mid:
                if "error" in m:
                    raise QaError(f"{method}: {m['error']}")
                return dict(m.get("result", {}))
            self._event(m)

    def _event(self, m: dict[str, Any]) -> None:
        meth, p = m.get("method", ""), m.get("params", {})
        if meth == "Runtime.consoleAPICalled" and p["type"] in ("error", "assert"):
            self.problems.append(
                "console."
                + p["type"]
                + ": "
                + " ".join(str(a.get("value", a.get("description", ""))) for a in p["args"])[:200]
            )
        elif meth == "Runtime.exceptionThrown":
            d = p["exceptionDetails"]
            self.problems.append(
                "exception: " + str(d.get("exception", {}).get("description", d["text"]))[:200]
            )
        elif meth == "Log.entryAdded" and p["entry"]["level"] == "error":
            e = p["entry"]
            if not e.get("url", "").endswith(
                "favicon.ico"
            ):  # CSP violations and failed loads arrive here
                self.problems.append("log.error: " + e["text"][:160] + " " + e.get("url", "")[:80])
        elif meth == "Network.responseReceived" and p["response"]["status"] >= 400:
            u = p["response"]["url"]
            if u.startswith(self.origin) and not u.endswith("favicon.ico"):
                self.problems.append(f"http {p['response']['status']} {u[:100]}")
        elif meth == "Page.javascriptDialogOpening":
            self.problems.append("dialog: " + p["message"][:80])
            self.ws.send(
                json.dumps(
                    {
                        "id": 10_000_000 + self._id,
                        "method": "Page.handleJavaScriptDialog",
                        "params": {"accept": True},
                    }
                )
            )

    def pump(self, secs: float) -> None:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            try:
                self._event(json.loads(self.ws.recv(timeout=0.2)))
            except TimeoutError:
                pass

    def js(self, expr: str) -> Any:
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            self.problems.append("eval: " + str(r["exceptionDetails"])[:160])
        return r.get("result", {}).get("value")

    def goto(self, url: str, settle: float = 1.2) -> None:
        self.send("Page.navigate", url=url)
        wait_for(
            lambda: self.js("document.readyState") == "complete", 20, f"{url} to load", every=0.1
        )
        self.pump(settle)  # htmx fragments, SSE connect

    def size(self, w: int, h: int, mobile: bool) -> None:
        self.send(
            "Emulation.setDeviceMetricsOverride",
            width=w,
            height=h,
            deviceScaleFactor=1,
            mobile=mobile,
        )

    def shot(self, path: Path) -> None:
        r = self.send("Page.captureScreenshot", format="png", captureBeyondViewport=True)
        path.write_bytes(base64.b64decode(r["data"]))

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.ws.close()


def start_browser(exe: str, tmp: Path, port: int) -> subprocess.Popen[bytes]:
    prof = tmp / "profile"
    prof.mkdir()
    log = open(tmp / "browser.log", "wb")  # noqa: SIM115
    return subprocess.Popen(  # noqa: S603
        [exe, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={prof}", "--no-first-run",
         "--no-default-browser-check", "--disable-gpu", "--disable-extensions", "--disable-sync", "about:blank"],
        stdout=log, stderr=log, stdin=subprocess.DEVNULL,
    )  # fmt: skip


def stop(proc: subprocess.Popen[bytes] | None, grace: float = 8.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


# ------------------------------------------------------------------------------------------------ the checks
@dataclass
class Check:
    page: str
    size: str
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def check_page(
    p: Any,
    base: str,
    spec: tuple[str, str, tuple[str, ...], tuple[str, ...]],
    size: tuple[str, int, int, bool],
    out: Path | None,
) -> Check:
    """Visit one page at one size and collect every problem. `p` is a Page (or a fake in the tests)."""
    name, path, selectors, texts = spec
    label, w, h, mobile = size
    res = Check(name, label)
    p.size(w, h, mobile)
    p.problems.clear()
    p.goto(base + path)
    status = p.js("(performance.getEntriesByType('navigation')[0]||{}).responseStatus")
    if status != 200:
        res.problems.append(f"HTTP {status}, expected 200")
    where = p.js("location.pathname")
    if not str(where).startswith(path.split("?")[0]):
        res.problems.append(f"ended on {where} (login lost?)")
    for sel in selectors:
        if not p.js(f"!!document.querySelector({json.dumps(sel)})"):
            res.problems.append(f"missing element {sel}")
    body = str(p.js("document.body ? document.body.innerText.toLowerCase() : ''") or "")
    for t in texts:
        if t not in body:
            res.problems.append(f"missing text {t!r}")
    if not p.js("(document.title||'').trim().length>0"):
        res.problems.append("empty <title>")
    sw, iw = p.js("[document.documentElement.scrollWidth, window.innerWidth]")
    if label == "phone" and sw > iw:
        res.problems.append(f"horizontal overflow at {iw}px: content is {sw}px wide")
    res.problems += list(dict.fromkeys(p.problems))
    if out is not None:
        p.shot(out / f"{name}-{label}.png")
    return res


def nav_links(p: Any, base: str) -> list[str]:
    """Every console nav link (so a page added to the nav is visited too, with the generic checks)."""
    p.goto(base + "/dashboard", 0.5)
    got = p.js("[...document.querySelectorAll('nav.nav a')].map(a => a.getAttribute('href'))") or []
    return [str(x) for x in got if str(x).startswith("/dashboard")]


def login(p: Any, base: str, token: str) -> None:
    p.goto(base + "/dashboard/login", 0.3)
    p.js(
        f"document.querySelector('input[name=token]').value = {json.dumps(token)}; document.querySelector('form').submit()"
    )
    wait_for(
        lambda: p.js("location.pathname") == "/dashboard", 15, "the login to land on /dashboard"
    )
    p.pump(0.5)


def tour(p: Any, base: str, token: str, out: Path | None, pages: tuple = PAGES) -> list[Check]:
    login(p, base, token)
    results: list[Check] = []
    known = {s[1] for s in pages}
    extra = [
        ("nav:" + h.strip("/").split("/")[-1], h, (), ())
        for h in nav_links(p, base)
        if h not in known
    ]
    for size in SIZES:
        for spec in (*pages, *extra):
            results.append(check_page(p, base, spec, size, out))
    return results


def render(results: list[Check]) -> str:
    lines = [f"{'page':<12}{'size':<9}result"]
    for r in results:
        lines.append(
            f"{r.page:<12}{r.size:<9}" + ("ok" if r.ok else "FAIL: " + "; ".join(r.problems))
        )
    bad = sum(not r.ok for r in results)
    lines.append("")
    lines.append(
        f"{len(results) - bad}/{len(results)} checks passed"
        + ("" if not bad else f", {bad} FAILED")
    )
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ orchestration
def run(out: Path, browser: str) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="console-qa-")).resolve()
    hub = br = None
    page = None
    try:
        db = tmp / "hub.db"
        port, cdp = free_port(), free_port()
        if port == PROD_PORT:
            raise QaError("refusing: the free port is the production hub's")
        owner = hub_cli(tmp, db, "init")
        tokens = {
            a: hub_cli(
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
            for a, k, t, m in AGENTS
        }
        hub = start_hub(tmp, db, port)
        base = f"http://127.0.0.1:{port}"
        wait_for(
            lambda: urllib.request.urlopen(base + "/healthz", timeout=2).status == 200,
            40,
            "the dev hub",
        )  # noqa: S310
        seed(base, db, owner, tokens)
        br = start_browser(browser, tmp, cdp)
        wait_for(
            lambda: (
                urllib.request.urlopen(f"http://127.0.0.1:{cdp}/json/version", timeout=2).status
                == 200
            ),
            30,
            "the browser",
        )  # noqa: S310
        page = Page(cdp)
        page.origin = base
        out.mkdir(parents=True, exist_ok=True)
        results = tour(page, base, owner, out)
    except QaError as e:
        print(f"setup error: {e}", file=sys.stderr)
        return 2
    finally:
        if page is not None:
            page.close()
        stop(br)
        stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)  # hub.db, the browser profile, logs
    text = render(results)
    print(text)
    (out / "report.txt").write_text(text + "\n")
    print(f"screenshots + report: {out}")
    return 0 if all(r.ok for r in results) else 1


def default_out(sd: str | None, when: datetime) -> Path:
    stamp = f"qa-{when:%Y%m%d-%H%M%S}"
    return (
        Path(sd) / "demo" / "console" / stamp
        if sd
        else Path(tempfile.gettempdir()) / f"console-{stamp}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument(
        "--out",
        type=Path,
        help="where screenshots and report.txt go (default $SD/demo/console/qa-<time>/)",
    )
    ap.add_argument(
        "--browser",
        help="path to a Chromium-family browser (default: Edge, Chrome, Chromium, $CONSOLE_QA_BROWSER)",
    )
    a = ap.parse_args(argv)
    try:
        import websockets.sync.client  # noqa: F401
    except ImportError:
        print("SKIP: the `websockets` package is not installed (uv sync)")
        return 0
    exe = find_browser(a.browser)
    if exe is None:
        print(
            "SKIP: no Chromium-family browser found (Edge, Chrome or Chromium; or set CONSOLE_QA_BROWSER)"
        )
        return 0
    return run(a.out or default_out(os.environ.get("SD"), datetime.now()), exe)


if __name__ == "__main__":
    sys.exit(main())

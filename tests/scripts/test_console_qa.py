"""scripts/console_qa.py: the logic around the browser tour (fake page, fake PATH, real throwaway processes). The live tour
(headless browser + dev hub, ~30 s) runs with `make console-qa`; here only when CONSOLE_QA_LIVE=1."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("console_qa", ROOT / "scripts" / "console_qa.py")
assert SPEC is not None and SPEC.loader is not None
qa = importlib.util.module_from_spec(SPEC)
sys.modules["console_qa"] = qa
SPEC.loader.exec_module(qa)

SPEC_OK = ("work", "/dashboard/work", ("#work", ".col"), ("goal one",))
DESKTOP, PHONE = qa.SIZES


class FakePage:
    """What the page 'contains'; answers the JS expressions check_page / nav_links ask."""

    def __init__(self, *, status=200, path="/dashboard/work", els=("#work", ".col"), text="goal one here", title="Work",
                 scroll=(390, 390), problems=(), nav=()):  # fmt: skip
        self.status, self.path, self.els, self.text, self.title, self.scroll = (
            status,
            path,
            set(els),
            text,
            title,
            scroll,
        )
        self.problems: list[str] = []
        self._seen = list(problems)
        self.nav = list(nav)
        self.shots: list[Path] = []
        self.visited: list[str] = []

    def size(self, w, h, mobile):
        self.sz = (w, h, mobile)  # noqa: E704

    def goto(self, url, settle=1.2):
        self.visited.append(url)
        self.problems.extend(self._seen)  # noqa: E702,E704

    def shot(self, path):
        self.shots.append(path)
        Path(path).write_bytes(b"png")  # noqa: E702,E704

    def pump(self, s):
        pass  # noqa: E704

    def js(self, expr):
        if "responseStatus" in expr:
            return self.status
        if expr == "location.pathname":
            return self.path
        if "querySelector(" in expr and "!!" in expr:
            return any(f'"{e}"' in expr for e in self.els)
        if "innerText.toLowerCase" in expr:
            return self.text
        if "document.title" in expr:
            return bool(self.title)
        if "scrollWidth" in expr:
            return list(self.scroll)
        if "nav.nav a" in expr:
            return self.nav
        raise AssertionError(expr)


def check(page, size=DESKTOP, spec=SPEC_OK, out=None):
    return qa.check_page(page, "http://127.0.0.1:1", spec, size, out)


# ------------------------------------------------------------------------------------------------ browser discovery
def test_find_browser_prefers_explicit_then_env_then_known_names_and_returns_none(
    tmp_path, monkeypatch
):
    def exe(name, mode=0o755):
        f = tmp_path / name
        f.write_text("#!/bin/sh\n")
        f.chmod(mode)
        return str(f)

    mine, other, noexec = exe("mine"), exe("other"), exe("noexec", 0o644)
    monkeypatch.setattr(
        qa, "BROWSERS", ("chromium", "chrome")
    )  # the machine's real Edge/Chrome must not leak in
    nothing = lambda n: None  # noqa: E731
    assert (
        qa.find_browser(mine, env={"CONSOLE_QA_BROWSER": other}, which=nothing) == mine
    )  # explicit wins
    assert (
        qa.find_browser(None, env={"CONSOLE_QA_BROWSER": other}, which=nothing) == other
    )  # then the env var
    assert (
        qa.find_browser(None, env={}, which=lambda n: other if n == "chrome" else None) == other
    )  # then known names
    assert qa.find_browser(noexec, env={}, which=nothing) is None  # not executable: skipped
    assert qa.find_browser(str(tmp_path / "missing"), env={}, which=nothing) is None


def test_no_browser_means_skip_with_exit_0_not_a_failure(monkeypatch, capsys):
    monkeypatch.setattr(qa, "find_browser", lambda *a, **k: None)
    assert qa.main(["--out", "/nonexistent/never-created"]) == 0
    assert "SKIP" in capsys.readouterr().out
    assert not Path("/nonexistent/never-created").exists()


# ------------------------------------------------------------------------------------------------ the per-page assertions
def test_a_healthy_page_passes_and_saves_a_screenshot(tmp_path):
    p = FakePage()
    r = check(p, out=tmp_path)
    assert r.ok and r.problems == [] and (tmp_path / "work-desktop.png").exists()


@pytest.mark.parametrize(
    ("kw", "needle"),
    [
        ({"status": 500}, "HTTP 500"),
        ({"status": 302}, "HTTP 302"),
        ({"path": "/dashboard/login"}, "login lost"),
        ({"els": ("#work",)}, "missing element .col"),
        ({"text": "nothing"}, "missing text 'goal one'"),
        ({"title": ""}, "empty <title>"),
        ({"problems": ["log.error: Refused to apply inline style (CSP)"]}, "CSP"),
        ({"problems": ["http 404 http://127.0.0.1:1/dashboard/static/x.js"]}, "http 404"),
        ({"problems": ["exception: TypeError x"]}, "exception"),
    ],
)
def test_every_kind_of_problem_fails_the_page(kw, needle):
    r = check(FakePage(**kw))
    assert not r.ok and any(needle in x for x in r.problems), r.problems


def test_horizontal_overflow_only_matters_on_the_phone_size():
    wide = FakePage(scroll=(1100, 390))
    assert check(wide, PHONE).problems == ["horizontal overflow at 390px: content is 1100px wide"]
    assert check(FakePage(scroll=(1500, 1440)), DESKTOP).ok  # desktop: not asserted


def test_repeated_console_problems_are_reported_once():
    r = check(FakePage(problems=["log.error: boom", "log.error: boom"]))
    assert r.problems == ["log.error: boom"]


def test_the_tour_also_visits_nav_links_it_does_not_know_and_the_report_counts(
    monkeypatch, tmp_path
):
    p = FakePage(nav=["/dashboard/work", "/dashboard/newpage", "/elsewhere"])
    monkeypatch.setattr(qa, "login", lambda *a: None)
    res = qa.tour(p, "http://127.0.0.1:1", "tok", tmp_path, pages=(SPEC_OK,))
    names = [(r.page, r.size) for r in res]
    assert names == [
        ("work", "desktop"),
        ("nav:newpage", "desktop"),
        ("work", "phone"),
        ("nav:newpage", "phone"),
    ]
    assert any(v.endswith("/dashboard/newpage") for v in p.visited) and not any(
        "elsewhere" in v for v in p.visited
    )
    text = qa.render(res)
    assert (
        "FAIL" in text
    )  # the fake page lacks the work.html elements for the unknown page? no: generic spec has none
    ok = qa.render([qa.Check("a", "desktop"), qa.Check("b", "phone", ["boom"])])
    assert "1/2 checks passed, 1 FAILED" in ok and "FAIL: boom" in ok


# ------------------------------------------------------------------------------------------------ never prod, always cleaned up
def test_the_dev_hub_environment_carries_nothing_from_the_callers_hub_settings(monkeypatch):
    for k in (
        "HUB_TOKEN_ADMIN",
        "HUB_URL",
        "HUB_DB_PATH",
        "HUB_PUBLIC_ENABLED",
        "HUB_PUBLIC_BASE_URL",
    ):
        monkeypatch.setenv(k, "leak")
    env = qa.clean_env({"HUB_DB_PATH": "/tmp/x/db"})
    assert env["HUB_DB_PATH"] == "/tmp/x/db" and not [
        k for k in env if k.startswith("HUB_") and k != "HUB_DB_PATH"
    ]
    assert "leak" not in env.values()


def test_the_hub_snippet_refuses_the_prod_port_and_a_database_outside_its_temp_dir(tmp_path):
    def run(db, port, tmp):
        return subprocess.run([sys.executable, "-c", qa.HUB_SNIPPET, str(port), str(tmp)], cwd=ROOT, capture_output=True, text=True,
                              env={**qa.clean_env({"PYTHONPATH": str(ROOT)}), "HUB_DB_PATH": str(db)}, timeout=60, check=False)  # fmt: skip

    r = run(tmp_path / "hub.db", 8700, tmp_path)
    assert r.returncode != 0 and "refusing" in r.stderr
    other = tmp_path.parent / "elsewhere.db"
    r = run(other, 8791, tmp_path)
    assert r.returncode != 0 and "refusing" in r.stderr
    assert qa.free_port() != 8700


def test_stop_terminates_and_kills_a_process_that_ignores_sigterm():
    p = subprocess.Popen(["sleep", "30"])
    qa.stop(p)
    assert p.poll() is not None
    stubborn = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('up',flush=True);time.sleep(30)",
        ],
        stdout=subprocess.PIPE,
    )
    assert stubborn.stdout is not None and stubborn.stdout.readline().strip() == b"up"
    qa.stop(stubborn, grace=0.5)
    assert stubborn.poll() is not None
    qa.stop(None)  # nothing to stop


def test_default_out_goes_under_sd_when_set():
    when = datetime(2026, 11, 22, 21, 5, 9)
    assert qa.default_out("/x/run", when) == Path("/x/run/demo/console/qa-20261122-210509")
    assert qa.default_out(None, when).name == "console-qa-20261122-210509"


@pytest.mark.skipif(
    os.environ.get("CONSOLE_QA_LIVE") != "1",
    reason="live headless-browser tour: CONSOLE_QA_LIVE=1 (or make console-qa)",
)
def test_live_tour(tmp_path):
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "console_qa.py"), "--out", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert r.returncode == 0, r.stdout[-800:] + r.stderr[-400:]


# ------------------------------------------------------------------------------------------------ the click-through (TASK-078)
class RecordingPage(qa.Page):
    """A Page whose CDP channel is a list: records Input events, answers the element lookup with fixed coordinates."""

    def __init__(self, pos=(10.0, 20.0), select_ok=True):  # no browser: skip Page.__init__
        self.sent: list[tuple[str, dict]] = []
        self.pos, self.select_ok = pos, select_ok
        self.problems: list[str] = []

    def send(self, method, **params):
        self.sent.append((method, params))
        return {}

    def js(self, expr):
        if "getBoundingClientRect" in expr:
            return self.pos
        if "dispatchEvent" in expr:
            return self.select_ok
        raise AssertionError(expr)


def test_click_sends_a_real_mouse_move_press_release_at_the_element_centre():
    p = RecordingPage()
    p.click("button", "Go")
    assert [(m, a.get("type"), a.get("clickCount")) for m, a in p.sent] == [
        ("Input.dispatchMouseEvent", "mouseMoved", None),
        ("Input.dispatchMouseEvent", "mousePressed", 1),
        ("Input.dispatchMouseEvent", "mouseReleased", 1),
    ]
    assert all((a["x"], a["y"]) == (10.0, 20.0) for _, a in p.sent)


def test_a_double_click_is_two_press_release_pairs_with_click_counts_1_then_2():
    p = RecordingPage()
    p.click("button", count=2)
    counts = [a["clickCount"] for _, a in p.sent if a["type"] == "mousePressed"]
    assert counts == [1, 2] and sum(a["type"] == "mouseReleased" for _, a in p.sent) == 2


def test_clicking_or_choosing_something_that_is_not_there_is_an_error_not_a_silent_pass():
    with pytest.raises(qa.QaError, match="nothing to click"):
        RecordingPage(pos=None).click("#gone")
    with pytest.raises(qa.QaError, match="no <select>"):
        RecordingPage(select_ok=False).select_option("select", "x")


def test_a_click_that_would_land_on_something_else_is_an_error_and_nothing_is_sent():
    p = RecordingPage(pos="DIV.scrim")
    with pytest.raises(qa.QaError, match="would not arrive: DIV.scrim"):
        p.click("button")
    assert p.sent == []


def test_typing_clicks_the_field_first_then_inserts_text():
    p = RecordingPage()
    p.type_text("input", "hello")
    assert p.sent[-1] == ("Input.insertText", {"text": "hello"})
    assert any(a.get("type") == "mousePressed" for _, a in p.sent)


def test_a_step_turns_an_exception_or_a_page_problem_into_a_fail_row_and_still_shoots(tmp_path):
    p = FakePage()

    def boom():
        raise qa.QaError("timed out waiting for the confirm panel")

    r = qa.step(p, "x", boom, tmp_path)
    assert not r.ok and "timed out" in r.problems[0] and (tmp_path / "click-x.png").exists()

    def noisy():
        p.problems.append("http 500 /dashboard/work/goals")
        return "did it"

    r2 = qa.step(p, "y", noisy, tmp_path)
    assert not r2.ok and r2.problems == [
        "http 500 /dashboard/work/goals"
    ]  # a server error in a step fails it
    ok = qa.step(p, "z", lambda: "saw the note", tmp_path)
    assert ok.ok and ok.note == "saw the note" and "ok (saw the note)" in qa.render([ok])


def test_until_names_what_it_waited_for():
    p = FakePage()
    p.js = lambda expr: False  # type: ignore[method-assign]
    with pytest.raises(qa.QaError, match="the confirm panel"):
        qa.until(p, "false", "the confirm panel", timeout=0.3)


# ------------------------------------------------------------------ TASK-081 (the review's N1 / S1 / S2 / nits)
def _snippet_settings(tmp_path: Path, snippet: str) -> str:
    """Run the dev-hub snippet from a cwd that holds a .env, stopping right before uvicorn: what Settings the hub got."""
    (tmp_path / ".env").write_text(
        "HUB_PUBLIC_BASE_URL=https://prod.example\nHUB_BRAIN_MCP_URL=http://prod.example:1\n"
    )
    probe = snippet.replace(
        "uvicorn.run(",
        "print('RESULT', repr(app.state.settings.public_base_url), repr(app.state.settings.brain_mcp_url)); raise SystemExit(0)  # (",
    )
    r = subprocess.run([sys.executable, "-c", probe, "8791", str(tmp_path)], cwd=tmp_path, capture_output=True, text=True,
                       env={**qa.clean_env({"PYTHONPATH": str(ROOT)}), "HUB_DB_PATH": str(tmp_path / "hub.db")}, timeout=60, check=False)  # fmt: skip
    assert r.returncode == 0, r.stderr[-400:]
    return next(x for x in r.stdout.splitlines() if x.startswith("RESULT"))


def test_the_dev_hub_does_not_read_a_dotenv_in_its_working_directory(tmp_path):
    assert _snippet_settings(tmp_path, qa.HUB_SNIPPET) == "RESULT '' ''"
    # positive control: without `_env_file=None` the same .env DOES reach the hub (what the review reproduced)
    leaky = qa.HUB_SNIPPET.replace("_env_file=None, ", "")
    assert leaky != qa.HUB_SNIPPET
    assert (
        _snippet_settings(tmp_path, leaky)
        == "RESULT 'https://prod.example' 'http://prod.example:1'"
    )


class ClickPage(FakePage):
    """Enough of a page for the Agents and Security click flows."""

    def __init__(self, token="ahk_" + "X" * 40, toggles=False):
        super().__init__()
        self.token, self.toggles, self.gotos, self.clicks = token, toggles, 0, []

    def goto(self, url, settle=1.2):
        self.gotos += 1

    def click(self, sel, text=None, count=1):
        self.clicks.append((sel, text))

    def js(self, expr):
        present = expr.startswith("!!document.querySelector(")
        if "new-token" in expr and "innerText" in expr:
            return self.token
        if present and "new-token" in expr:
            # the token is shown right after the rotate and gone after the reload
            return self.gotos < 2
        if "outerHTML" in expr:
            return "<html></html>"
        if present and "toggle-off" in expr:
            return self.toggles
        return True


def test_the_rotate_step_leaves_no_screenshot_of_the_token(tmp_path):
    p = ClickPage()
    rows = qa.agent_steps(p, "http://x", tmp_path)
    assert [r.ok for r in rows] == [True, True], [r.problems for r in rows]
    names = sorted(f.name for f in tmp_path.iterdir())
    assert names == [
        "click-agents-token-gone-on-reload.png"
    ]  # no picture of the page that shows the new token
    assert "ahk_" not in " ".join(r.note for r in rows)
    shown = qa.step(p, "x", lambda: "ok", tmp_path)  # every other step still gets its screenshot
    assert shown.ok and (tmp_path / "click-x.png").exists()
    hidden = qa.step(p, "y", lambda: "ok", tmp_path, shoot=False)
    assert hidden.ok and not (tmp_path / "click-y.png").exists()


def test_a_security_step_with_nothing_to_switch_is_a_skip_not_a_pass(tmp_path):
    (row,) = qa.security_steps(ClickPage(toggles=False), "http://x", tmp_path)
    assert row.ok and row.skipped and "NOT tested" in row.note
    text = qa.render([row, qa.Check("a", "desktop")])
    assert "SKIP (" in text and "ok (" not in text.split("\n")[1]
    assert "1/2 checks passed, 1 SKIPPED" in text and "FAILED" not in text
    # with a real toggle the step runs the flow instead (the fake accepts every click and says "switched OFF" never,
    # so it is the flow's own check that fails: proof the SKIP branch is not taken)
    (live,) = qa.security_steps(ClickPage(toggles=True), "http://x", tmp_path)
    assert not live.skipped


def test_the_click_through_has_a_global_budget(tmp_path):
    ran = []
    qa._deadline[0] = qa.time.monotonic() - 1  # already used up
    try:
        r = qa.step(FakePage(), "late", lambda: ran.append(1), None)
    finally:
        qa._deadline[0] = None
    assert not r.ok and "budget used up" in r.problems[0] and ran == []
    assert qa.step(FakePage(), "fine", lambda: ran.append(1), None).ok and ran == [1]
    assert qa._deadline == [None]


def test_sigterm_and_sighup_run_the_teardown_and_the_handlers_are_restored(monkeypatch):
    import signal

    assert qa._terminate.__name__ == "_terminate"
    with pytest.raises(SystemExit) as e:
        qa._terminate(signal.SIGTERM, None)
    assert e.value.code == 128 + signal.SIGTERM
    seen = {}
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}

    def boom():
        seen.update({s: signal.getsignal(s) for s in before})
        raise qa.QaError("stop here")

    monkeypatch.setattr(qa, "free_port", boom)
    assert qa.run(Path("/nonexistent-out"), "/bin/true") == 2
    assert all(h is qa._terminate for h in seen.values())  # installed while running ...
    assert {s: signal.getsignal(s) for s in before} == before  # ... and put back afterwards


# ------------------------------------------------------------------ TASK-083: killing the wrapper must reach the python
def _wrapper_in_tmp(tmp_path: Path, wrapper_text: str) -> tuple[subprocess.Popen, Path]:
    """A tmp 'repo' holding the given wrapper and a stand-in console_qa.py that records its pid and waits to be killed."""
    (tmp_path / "scripts").mkdir()
    sh = tmp_path / "scripts" / "console-qa.sh"
    sh.write_text(wrapper_text)
    sh.chmod(0o755)
    pidfile = tmp_path / "pid"
    (tmp_path / "scripts" / "console_qa.py").write_text(
        f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [str(sh)], cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )  # noqa: S603
    for _ in range(200):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.1)
    return proc, pidfile


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_the_wrapper_execs_the_python_so_killing_it_kills_the_script(tmp_path):
    real = (ROOT / "scripts" / "console-qa.sh").read_text()
    proc, pidfile = _wrapper_in_tmp(tmp_path, real)
    try:
        assert pidfile.read_text(), "the stand-in script never started"
        assert (
            int(pidfile.read_text()) == proc.pid
        )  # the wrapper's own pid IS the python: nothing in between
        proc.terminate()
        assert proc.wait(timeout=10) != 0
        assert not _alive(int(pidfile.read_text()))
    finally:
        if proc.poll() is None:
            proc.kill()


def test_positive_control_the_old_uv_run_wrapper_leaves_the_python_behind(tmp_path):
    old = (ROOT / "scripts" / "console-qa.sh").read_text().split("PY=")[
        0
    ] + 'exec uv run python scripts/console_qa.py "$@"\n'
    proc, pidfile = _wrapper_in_tmp(tmp_path, old)
    try:
        assert pidfile.read_text()
        child = int(pidfile.read_text())
        assert child != proc.pid  # uv is still the parent: a signal to it does not stop the script
    finally:
        proc.kill()
        proc.wait(timeout=10)
        with contextlib.suppress(OSError):
            os.kill(child, 9)

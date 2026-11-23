"""scripts/console_qa.py: the logic around the browser tour (fake page, fake PATH, real throwaway processes). The live tour
(headless browser + dev hub, ~30 s) runs with `make console-qa`; here only when CONSOLE_QA_LIVE=1."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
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

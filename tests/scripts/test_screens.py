"""NIGHT-15: `make screens` picks the browser tests a change can touch, and all of them when it cannot tell."""

from __future__ import annotations

import subprocess
from pathlib import Path

from scripts import screens

# in two halves: the Makefile finds browser files by these words, and this is not one
BROWSER = "from tests.console.browser" + "_page import find_browser\n"
# the files of this made-up repository are named like real ones: a guard wants every named template and asset to exist
T = "hub/dashboard/templates/console"
ROUTER = 'router = APIRouter(prefix="/dashboard")\n'
FILES = {
    "hub/console/pad_router.py": ROUTER
    + '@router.get("/pad")\ndef a():\n    return render("console/chat.html")\n',
    "hub/console/pad_view.py": "X = 1\n",
    "hub/console/uses_view.py": "from hub.console import pad_view\n"
    + ROUTER
    + '@router.get("/shown")\ndef b(): ...\n',
    "hub/console/lonely.py": "Y = 2\n",
    f"{T}/base_console.html": "<script src=\"{{ asset('live.js') }}\"></script>",
    f"{T}/chat.html": '{% extends "console/base_console.html" %}{% include "console/_chat_row.html" %}'
    "<script src=\"{{ asset('newtask.js') }}\"></script>",
    f"{T}/_chat_row.html": '<li data-qa="pad-row">x</li>',
    f"{T}/orphan.html": "<p>x</p>",
    "hub/dashboard/static/newtask.js": "document.getElementById('pad-text')",
    "hub/dashboard/static/live.js": "1",
    "tests/console/test_pad.py": BROWSER + 'page.goto(f"{base}/dashboard/pad")\n',
    "tests/console/test_row.py": BROWSER + "page.click('[data-qa=pad-row]')\n",
    "tests/console/test_other.py": BROWSER + 'page.goto(f"{base}/dashboard/shown")\n',
    "tests/console/test_sweep.py": BROWSER + "for u in qa.PAGES: ...\n",
    "tests/console/test_no_browser.py": '"/dashboard/pad"\n',
}


def names(*n: str) -> list[str]:
    return [f"tests/console/test_{x}.py" for x in n]


ALL = names("other", "pad", "row", "sweep")


def repo(tmp_path: Path) -> Path:
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    who = ["-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], [*who, "commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    return tmp_path


def picked(root: Path, *files: str) -> list[str]:
    return screens.choose(root, list(files))[0]


def test_a_change_picks_the_tests_of_its_page_and_of_its_ids(tmp_path):
    root = repo(tmp_path)
    assert picked(root, f"{T}/_chat_row.html") == names("pad", "row", "sweep")
    assert picked(root, "hub/dashboard/static/newtask.js") == names("pad", "sweep")
    assert picked(root, "hub/console/pad_view.py") == names("other", "sweep")  # by who imports it


def test_what_is_on_every_page_or_cannot_be_placed_picks_all(tmp_path):
    root = repo(tmp_path)
    for path in (
        f"{T}/base_console.html",
        "hub/dashboard/static/live.js",
        "hub/console/lonely.py",
        f"{T}/orphan.html",
        f"{T}/removed.html",
    ):
        assert picked(root, path) == ALL, path
    assert picked(root, f"{T}/_chat_row.html", "hub/console/lonely.py") == ALL


def test_the_hint_shows_until_the_state_has_passed(tmp_path):
    root = repo(tmp_path)
    assert screens.hint(root, "main") == ""
    (root / "hub/console/lonely.py").write_text("Y = 3\n")
    assert "`make screens` has not passed" in screens.hint(root, "HEAD")
    screens.stamp(root).write_text(screens.state(root) + "\n")
    assert screens.hint(root, "HEAD") == ""
    (root / "hub/console/lonely.py").write_text("Y = 4\n")
    assert screens.hint(root, "HEAD") != ""


def test_a_test_that_opens_home_by_its_bare_address_is_picked(tmp_path):
    root = repo(tmp_path)
    home = {
        "hub/console/home_router.py": ROUTER + '@router.get("")\ndef h():\n    return render("console/_home.html")\n',
        f"{T}/_home.html": '<p data-qa="home-line">x</p>',
        "tests/console/test_bare.py": BROWSER + 'page.goto(f"{base}/dashboard", 1.0)\n',
        "tests/console/test_asked.py": BROWSER + "page.goto(f'{base}/dashboard/?tab=1')\n",
        "tests/console/test_line.py": BROWSER + "page.click('[data-qa=home-line]')\n",
    }  # fmt: skip
    for name, text in home.items():
        (root / name).write_text(text)
    # /dashboard/pad and /dashboard/shown go on: they are not Home
    assert picked(root, f"{T}/_home.html") == names("asked", "bare", "line", "sweep")
